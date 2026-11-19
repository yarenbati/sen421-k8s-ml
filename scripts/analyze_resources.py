"""Summarize saved API resource samples over the active load interval.

Uses Python's standard library. Raw run files are read without modification.
"""

import argparse
import csv
import hashlib
import json
import math
import re
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
ANALYSIS_VERSION = "resource-analysis-2"


class AnalysisIntegrityError(ValueError):
    """Identity/configuration ambiguity invalidates the run-level resource summary."""


class ObservationUnavailable(ValueError):
    """A missing/boundary-filtered metric is an ordinary observation exclusion."""


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def read_rows(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
            if line.strip()]


def epoch(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.utcoffset() is None:
        raise ValueError("A metric/collection timestamp has no timezone")
    return parsed.timestamp()


def seconds(value):
    parts = re.findall(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|ms|s|m|h)", value)
    if not parts or "".join(number + unit for number, unit in parts) != value:
        raise ValueError(f"Unsupported metric window: {value}")
    factors = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": .001,
               "s": 1, "m": 60, "h": 3600}
    result = sum(float(number) * factors[unit] for number, unit in parts)
    if not math.isfinite(result) or result <= 0:
        raise ValueError("Metric window must be finite and positive")
    return result


def quantity(value):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([A-Za-z]*)", value)
    factors = {"": 1, "n": 1e-9, "u": 1e-6, "m": .001, "k": 1e3,
               "K": 1e3, "M": 1e6, "G": 1e9, "Ki": 1024,
               "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}
    if not match or match[2] not in factors:
        raise ValueError(f"Unsupported metric quantity: {value}")
    result = float(match[1]) * factors[match[2]]
    if not math.isfinite(result):
        raise ValueError("Metric quantity must be finite")
    return result


def api_status(pod):
    return next((container for container in pod.get("status", {}).get("containerStatuses", [])
                 if container["name"] == "api"), None)


def running_api(pods):
    """Include a running API container even if its Pod is not Ready."""
    result = {}
    for pod in pods["items"]:
        container = api_status(pod)
        if container is None:
            if pod.get("status", {}).get("phase") == "Running":
                raise AnalysisIntegrityError("Running pod has no API container status")
            continue
        if "running" not in container.get("state", {}):
            continue
        name = pod["metadata"]["name"]
        if name in result:
            raise AnalysisIntegrityError(f"Duplicate pod name in state snapshot: {name}")
        identity = (pod["metadata"]["uid"], container.get("containerID"),
                    container.get("imageID"))
        if not all(identity) or container.get("restartCount") != 0:
            raise AnalysisIntegrityError(f"Missing or restarted API container identity: {name}")
        started = container["state"]["running"].get("startedAt")
        result[name] = {"identity": identity,
                        "started_epoch": epoch(started) if started else None}
    if not result:
        raise ObservationUnavailable("No running API containers in state snapshot")
    return result


def aggregate(frame, identities, collected, active_start, active_end):
    data = frame["pod_metrics"]["items"]
    by_name = {item["metadata"]["name"]: item for item in data}
    if len(by_name) != len(data):
        raise AnalysisIntegrityError("Duplicate pod names in metrics response")
    cpu, memory, key, readings = 0.0, 0.0, [], []
    for name, expected in sorted(identities.items()):
        item = by_name.get(name)
        if item is None:
            raise ObservationUnavailable(f"Missing running-container metrics: {name}")
        if item["metadata"].get("namespace", "sen421") != "sen421":
            raise AnalysisIntegrityError(f"Unexpected metrics namespace: {name}")
        stamp = epoch(item["timestamp"])
        window = seconds(item["window"])
        if stamp > collected:
            if stamp - collected > 10:
                raise AnalysisIntegrityError(f"Metric clock is over ten seconds ahead: {name}")
            raise ObservationUnavailable(f"Metric timestamp after collection time: {name}")
        if not active_start <= stamp <= active_end:
            raise ObservationUnavailable(f"Metric timestamp outside active interval: {name}")
        if collected - stamp > 45:
            raise ObservationUnavailable(f"Stale metric reading: {name}")
        if stamp - window < active_start:
            raise ObservationUnavailable(f"CPU window starts before active load: {name}")
        if expected["started_epoch"] is not None and stamp - window < expected["started_epoch"]:
            raise ObservationUnavailable(f"CPU window predates current container: {name}")
        containers = [row for row in item["containers"] if row["name"] == "api"]
        if not containers:
            raise ObservationUnavailable(f"Missing API metrics: {name}")
        if len(containers) > 1:
            raise AnalysisIntegrityError(f"Duplicate API metrics: {name}")
        usage = containers[0]["usage"]
        pod_cpu = quantity(usage["cpu"])
        pod_memory = quantity(usage["memory"]) / 1024**2
        cpu += pod_cpu
        memory += pod_memory
        key.append((name, *expected["identity"], item["timestamp"]))
        readings.append((window, pod_cpu, pod_memory))
    return cpu, memory, tuple(key), tuple(readings)


def temporal_diagnostics(timeline, active):
    """Describe where eligible collections occur; do not infer continuous coverage."""
    inside = [row for row in timeline if row["in_active_window"]]
    distinct = sorted(row["relative_to_load_start_s"] for row in inside if row["distinct"])
    complete = sum(row["aggregate_complete"] for row in inside)
    bins = []
    for index in range(6):
        left, right = active * index / 6, active * (index + 1) / 6
        rows = [row for row in inside if left <= row["relative_to_load_start_s"]
                and (row["relative_to_load_start_s"] < right
                     or index == 5 and row["relative_to_load_start_s"] <= right)]
        bins.append({
            "start_offset_s": left, "end_offset_s": right,
            "collection_attempts": len(rows),
            "complete_aggregate_observations": sum(row["aggregate_complete"] for row in rows),
            "new_distinct_eligible_aggregates": sum(row["distinct"] for row in rows),
            "exclusion_reasons": dict(Counter(row["reason"] for row in rows
                                               if not row["aggregate_complete"])),
        })
    between = [right - left for left, right in zip(distinct, distinct[1:])]
    boundary_points = [0, *distinct, active]
    return {
        "basis": "Collection timestamps; these counts/gaps do not measure continuous CPU-time coverage.",
        "complete_collection_fraction": complete / len(inside) if inside else None,
        "excluded_collection_fraction": (len(inside) - complete) / len(inside) if inside else None,
        "first_new_eligible_collection_offset_s": distinct[0] if distinct else None,
        "last_new_eligible_collection_offset_s": distinct[-1] if distinct else None,
        "leading_gap_to_first_new_eligible_collection_s": distinct[0] if distinct else active,
        "trailing_gap_since_last_new_eligible_collection_s": active - distinct[-1] if distinct else active,
        "largest_gap_between_new_eligible_collections_s": max(between, default=None),
        "largest_gap_including_boundaries_s": max(right - left for left, right in
                                                   zip(boundary_points, boundary_points[1:])),
        "bins_with_new_eligible_aggregates": sum(row["new_distinct_eligible_aggregates"] > 0 for row in bins),
        "equal_time_bins": bins,
    }


def control_snapshot_checks(files, run_dir, case, metadata, issues):
    """Check the saved configuration controls, without calling Kubernetes."""
    def control(name):
        files[name] = run_dir / name
        try:
            return read_json(files[name])
        except (OSError, ValueError) as exc:
            issues.append(f"Configuration control unavailable: {name}: {type(exc).__name__}")
            return None

    before, after = control("deployment_before.json"), control("deployment_after.json")
    reference = None
    if before is not None:
        try:
            reference = (before["metadata"]["uid"], before["spec"]["template"])
            if after is not None and (after["metadata"]["uid"], after["spec"]["template"]) != reference:
                issues.append("Deployment identity or pod template changed in saved controls")
            if case != "C" and any(value["spec"].get("replicas") != metadata["replicas"]
                                    for value in (before, after) if value is not None):
                issues.append("Fixed Deployment desired replica count changed in saved controls")
        except (KeyError, TypeError) as exc:
            issues.append(f"Malformed Deployment configuration control: {exc}")

    hpas = control("hpas_before.json")
    hpa_reference = None
    if hpas is not None:
        try:
            targets = [row for row in hpas["items"] if
                       row["spec"]["scaleTargetRef"].get("name") == "sentiment-api"]
            if case == "C":
                if len(targets) != 1 or targets[0]["spec"] != metadata.get("hpa_spec"):
                    issues.append("Initial HPA control disagrees with run metadata")
                else:
                    hpa_reference = (targets[0]["metadata"]["uid"], targets[0]["spec"])
                final_hpa = control("hpa_after.json")
                if final_hpa is not None and hpa_reference is not None and (
                        final_hpa["metadata"]["uid"], final_hpa["spec"]) != hpa_reference:
                    issues.append("HPA identity or specification changed in saved controls")
            else:
                final_hpas = control("hpas_after.json")
                if targets or final_hpas is not None and any(
                        row["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
                        for row in final_hpas["items"]):
                    issues.append("HPA controls a fixed-replica case in saved controls")
        except (KeyError, TypeError) as exc:
            issues.append(f"Malformed HPA configuration control: {exc}")
    return reference, hpa_reference


def validate_hpa_frame(frame, deployment_reference, hpa_reference):
    if deployment_reference is None or hpa_reference is None:
        raise AnalysisIntegrityError("Initial configuration reference is unavailable")
    deployment, hpa = frame["deployment"], frame["hpa"]
    if (deployment["metadata"]["uid"], deployment["spec"]["template"]) != deployment_reference:
        raise AnalysisIntegrityError("Deployment identity or pod template changed in HPA observation")
    if (hpa["metadata"]["uid"], hpa["spec"]) != hpa_reference:
        raise AnalysisIntegrityError("HPA identity or specification changed in observation")
    if not 1 <= deployment["spec"].get("replicas", 0) <= 3:
        raise AnalysisIntegrityError("HPA Deployment desired replicas are outside 1-3")
    expected = next(row for row in deployment_reference[1]["spec"]["containers"] if row["name"] == "api")
    for pod in frame["pods"]["items"]:
        container = next(row for row in pod["spec"]["containers"] if row["name"] == "api")
        if any(container.get(key) != expected.get(key) for key in
               ("image", "resources", "command", "args", "env")):
            raise AnalysisIntegrityError("API container configuration differs from Deployment template")


def analyze(run_dir, case):
    files = {name: run_dir / name for name in (
        "metadata.json", "client_timing.json", "summary.json",
        "resource_samples.jsonl", "pods_before.json")}
    metadata, timing, original = (read_json(files[name]) for name in (
        "metadata.json", "client_timing.json", "summary.json"))
    samples = read_rows(files["resource_samples.jsonl"])
    before = read_json(files["pods_before.json"])
    initial = running_api(before)
    if case == "C":
        if metadata.get("protocol_version") != "hpa-pilot-1" or len(initial) != 1:
            raise ValueError("C requires an HPA run with one initial API container")
        if metadata.get("initial_pod", {}).get("uid") != next(iter(initial.values()))["identity"][0]:
            raise ValueError("HPA metadata and initial pod identity disagree")
    else:
        count = 1 if case == "A" else 3
        if metadata.get("protocol_version") != 2 or metadata.get("replicas") != count:
            raise ValueError(f"Case {case} requires a fixed-replica run with {count} replicas")
        if len(initial) != count:
            raise ValueError("Initial pod state disagrees with the case")
        recorded = metadata.get("expected_pods", {})
        if {name: (row.get("uid"), row.get("container_id"), row.get("image_id"))
                for name, row in recorded.items()} != {
                    name: row["identity"] for name, row in initial.items()}:
            raise ValueError("Fixed-run metadata and initial pod identities disagree")

    start = timing["test_started_at_epoch_s"]
    active = timing["active_generation_s"]
    elapsed = timing["elapsed_test_to_stop_s"]
    if any(isinstance(value, bool) or not isinstance(value, (int, float))
           or not math.isfinite(value) or value <= 0 for value in (start, active, elapsed)):
        raise ValueError("Invalid client timing interval")
    if elapsed < active:
        raise ValueError("Client total duration is shorter than active generation")
    end = start + active
    issues = []
    if not original.get("complete"):
        issues.append("Source runner did not complete; results require review")
    wall_elapsed = timing["test_stopped_at_epoch_s"] - start
    if abs(wall_elapsed - elapsed) > 1:
        issues.append("Wall-clock and monotonic durations differ by over one second")
    deployment_reference, hpa_reference = control_snapshot_checks(
        files, run_dir, case, metadata, issues)
    if case != "C":
        files["pods_after.json"] = run_dir / "pods_after.json"
        try:
            final = running_api(read_json(files["pods_after.json"]))
            if {name: row["identity"] for name, row in final.items()} != {
                    name: row["identity"] for name, row in initial.items()}:
                issues.append("Fixed API container identities changed during the run")
        except (OSError, KeyError, TypeError, ValueError) as exc:
            issues.append(f"Final fixed-container identity check failed: {exc}")

    expected_image = next(iter(initial.values()))["identity"][2]
    known = {name: row["identity"] for name, row in initial.items()}
    seen, distinct_values, timeline = {}, [], []
    in_window, complete_count = 0, 0
    for number, frame in enumerate(samples, 1):
        row = {"sample_index": number, "collected_at": frame.get("collected_at_utc", frame.get("collected_at")),
               "relative_to_load_start_s": None, "in_active_window": False,
               "aggregate_complete": False, "distinct": False,
               "running_api_containers": None, "total_cpu_cores": None,
               "total_working_set_mib": None, "reason": "", "exclusion_kind": "",
               "running_api_names": "", "metric_identities": "", "metric_windows": ""}
        try:
            collected = epoch(row["collected_at"])
        except (AttributeError, TypeError, ValueError) as exc:
            issues.append(f"Unknown collection time in sample {number}: {exc}")
            row["reason"] = "Invalid collection timestamp"
            row["exclusion_kind"] = "integrity_issue"
            timeline.append(row)
            continue
        row["relative_to_load_start_s"] = collected - start
        if not start <= collected <= end:
            row["reason"] = "Collection outside active interval"
            row["exclusion_kind"] = "outside_active_interval"
            timeline.append(row)
            continue
        in_window += 1
        row["in_active_window"] = True
        try:
            if case == "C":
                validate_hpa_frame(frame, deployment_reference, hpa_reference)
            identities = running_api(frame["pods"]) if case == "C" else initial
            row["running_api_containers"] = len(identities)
            row["running_api_names"] = json.dumps(sorted(identities))
            for name, item in identities.items():
                identity = item["identity"]
                if identity[2] != expected_image:
                    raise AnalysisIntegrityError(f"API image differs from initial image: {name}")
                if name in known and known[name] != identity:
                    raise AnalysisIntegrityError(f"API container identity changed: {name}")
                known[name] = identity
            cpu, memory, key, values = aggregate(frame, identities, collected, start, end)
            if key in seen and seen[key] != values:
                raise AnalysisIntegrityError("Conflicting duplicate metric data")
            windows = [{"pod": identity[0], "metric_offset_s": epoch(identity[4]) - start,
                        "cpu_window_start_offset_s": epoch(identity[4]) - value[0] - start,
                        "cpu_window_end_offset_s": epoch(identity[4]) - start,
                        "cpu_window_s": value[0]}
                       for identity, value in zip(key, values)]
            row.update(aggregate_complete=True, distinct=key not in seen,
                       total_cpu_cores=cpu, total_working_set_mib=memory,
                       metric_identities=json.dumps(key), metric_windows=json.dumps(windows))
            complete_count += 1
            if key not in seen:
                seen[key] = values
                distinct_values.append((cpu, memory))
            else:
                row["reason"] = "Repeated aggregate metric vector"
                row["exclusion_kind"] = "duplicate_not_new_observation"
        except ObservationUnavailable as exc:
            row["reason"] = str(exc)
            row["exclusion_kind"] = "unavailable_or_boundary_filtered_metric"
        except (AnalysisIntegrityError, KeyError, TypeError, ValueError, StopIteration) as exc:
            row["reason"] = str(exc)
            row["exclusion_kind"] = "integrity_issue"
            issues.append(str(exc) or type(exc).__name__)
        timeline.append(row)

    issues = list(dict.fromkeys(issues))
    available = len(distinct_values) >= 2 and not issues
    means = maxima = (None, None)
    if available:
        means = tuple(statistics.mean(values) for values in zip(*distinct_values))
        maxima = tuple(max(values) for values in zip(*distinct_values))
    exclusions = Counter(row["reason"] for row in timeline
                         if row["in_active_window"] and not row["aggregate_complete"])
    status_keys = ("complete", "valid", "request_measurements_valid",
                   "resource_measurements_valid", "measurement_issues",
                   "functional_success", "functional_issues")
    summary = {
        "analysis_version": ANALYSIS_VERSION, "analysis_complete": True,
        "case": case, "source_run": str(run_dir),
        "source_runner_status": {key: original[key] for key in status_keys if key in original},
        "eligible_observation_summary_available": available,
        "resource_summary_available": available,
        "summary_scope": "Eligible distinct complete observations only; availability is not a representativeness certificate.",
        "full_run_time_average_available": False,
        "temporal_representativeness": "not_certified",
        "analysis_integrity_issues": issues,
        "active_interval_epoch_s": [start, end], "active_duration_s": active,
        "clock_wall_minus_monotonic_s": wall_elapsed - elapsed,
        "clock_consistency_tolerance_s": 1,
        "collection_attempts_total": len(samples),
        "collection_attempts_in_active_interval": in_window,
        "complete_aggregate_observations": complete_count,
        "distinct_eligible_aggregates": len(distinct_values),
        "in_window_exclusion_reasons": dict(exclusions),
        "temporal_diagnostics": temporal_diagnostics(timeline, active),
        "sampled_total_cpu_cores": {"mean": means[0], "maximum": maxima[0]},
        "sampled_total_working_set_mib": {"mean": means[1], "maximum": maxima[1]},
        "interpretation": "Distinct complete snapshot summaries; not exact time averages or physical peaks. Comparison eligibility requires protocol review.",
        "input_sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest()
                         for name, path in files.items() if path.is_file()},
        "analysis_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "protocol_sha256": (hashlib.sha256((ROOT / "docs/protocol.md").read_bytes()).hexdigest()
                            if (ROOT / "docs/protocol.md").is_file() else None),
        "analysis_policy_sha256": (hashlib.sha256((ROOT / "docs/resource_analysis_v2.md").read_bytes()).hexdigest()
                                   if (ROOT / "docs/resource_analysis_v2.md").is_file() else None),
    }
    return summary, timeline


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_dir", type=Path, help="Saved raw load_pilot or hpa_pilot directory")
    parser.add_argument("--case", required=True, choices=("A", "B", "C"))
    parser.add_argument("--output-dir", type=Path, help="New derived-output directory outside the raw run")
    args = parser.parse_args()
    run_dir = args.run_dir.resolve()
    try:
        summary, timeline = analyze(run_dir, args.case)
        suffix = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:6]
        output = (args.output_dir or ROOT / "results/analysis/preliminary" /
                  f"{args.case}-{run_dir.name}-{suffix}").resolve()
        if output == run_dir or output.is_relative_to(run_dir):
            raise ValueError("Derived output must be outside the raw run directory")
        output.mkdir(parents=True, exist_ok=False)
        summary["analysis_output_dir"] = str(output)
        (output / "resource_summary.json").write_text(
            json.dumps(summary, indent=2, allow_nan=False) + "\n", encoding="utf-8")
        with (output / "resource_observations.csv").open("w", newline="", encoding="utf-8") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(timeline[0]) if timeline else ["sample_index"])
            writer.writeheader()
            writer.writerows(timeline)
        with (output / "resource_time_bins.csv").open("w", newline="", encoding="utf-8") as stream:
            bins = summary["temporal_diagnostics"]["equal_time_bins"]
            writer = csv.DictWriter(stream, fieldnames=list(bins[0]))
            writer.writeheader()
            writer.writerows({**row, "exclusion_reasons": json.dumps(row["exclusion_reasons"])}
                             for row in bins)
        print(json.dumps(summary, indent=2, allow_nan=False))
        return 0 if summary["resource_summary_available"] else 1
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"Resource analysis failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
