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
ANALYSIS_VERSION = "resource-analysis-1"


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
                raise ValueError("Running pod has no API container status")
            continue
        if "running" not in container.get("state", {}):
            continue
        name = pod["metadata"]["name"]
        if name in result:
            raise ValueError(f"Duplicate pod name in state snapshot: {name}")
        identity = (pod["metadata"]["uid"], container.get("containerID"),
                    container.get("imageID"))
        if not all(identity) or container.get("restartCount") != 0:
            raise ValueError(f"Missing or restarted API container identity: {name}")
        started = container["state"]["running"].get("startedAt")
        result[name] = {"identity": identity,
                        "started_epoch": epoch(started) if started else None}
    if not result:
        raise ValueError("No unambiguous running API containers in state snapshot")
    return result


def aggregate(frame, identities, collected, active_start, active_end):
    data = frame["pod_metrics"]["items"]
    by_name = {item["metadata"]["name"]: item for item in data}
    if len(by_name) != len(data):
        raise ValueError("Duplicate pod names in metrics response")
    cpu, memory, key, readings = 0.0, 0.0, [], []
    for name, expected in sorted(identities.items()):
        item = by_name.get(name)
        if item is None:
            raise ValueError(f"Missing running-container metrics: {name}")
        if item["metadata"].get("namespace", "sen421") != "sen421":
            raise ValueError(f"Unexpected metrics namespace: {name}")
        stamp = epoch(item["timestamp"])
        window = seconds(item["window"])
        if not active_start <= stamp <= active_end:
            raise ValueError(f"Metric timestamp outside active interval: {name}")
        if stamp > collected:
            raise ValueError(f"Metric timestamp after collection time: {name}")
        if collected - stamp > 45:
            raise ValueError(f"Stale metric reading: {name}")
        if stamp - window < active_start:
            raise ValueError(f"CPU window starts before active load: {name}")
        if expected["started_epoch"] is not None and stamp - window < expected["started_epoch"]:
            raise ValueError(f"CPU window predates current container: {name}")
        containers = [row for row in item["containers"] if row["name"] == "api"]
        if len(containers) != 1:
            raise ValueError(f"Missing or duplicate API metrics: {name}")
        usage = containers[0]["usage"]
        pod_cpu = quantity(usage["cpu"])
        pod_memory = quantity(usage["memory"]) / 1024**2
        cpu += pod_cpu
        memory += pod_memory
        key.append((name, *expected["identity"], item["timestamp"]))
        readings.append((window, pod_cpu, pod_memory))
    return cpu, memory, tuple(key), tuple(readings)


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
               "total_working_set_mib": None, "reason": "", "metric_identities": ""}
        try:
            collected = epoch(row["collected_at"])
        except (AttributeError, TypeError, ValueError) as exc:
            issues.append(f"Unknown collection time in sample {number}: {exc}")
            row["reason"] = "Invalid collection timestamp"
            timeline.append(row)
            continue
        row["relative_to_load_start_s"] = collected - start
        if not start <= collected <= end:
            row["reason"] = "Collection outside active interval"
            timeline.append(row)
            continue
        in_window += 1
        row["in_active_window"] = True
        try:
            identities = running_api(frame["pods"]) if case == "C" else initial
            row["running_api_containers"] = len(identities)
            for name, item in identities.items():
                identity = item["identity"]
                if identity[2] != expected_image:
                    raise ValueError(f"API image differs from initial image: {name}")
                if name in known and known[name] != identity:
                    raise ValueError(f"API container identity changed: {name}")
                known[name] = identity
            cpu, memory, key, values = aggregate(frame, identities, collected, start, end)
            if key in seen and seen[key] != values:
                issues.append(f"Conflicting readings for identical metric timestamps: sample {number}")
                raise ValueError("Conflicting duplicate metric data")
            row.update(aggregate_complete=True, distinct=key not in seen,
                       total_cpu_cores=cpu, total_working_set_mib=memory,
                       metric_identities=json.dumps(key))
            complete_count += 1
            if key not in seen:
                seen[key] = values
                distinct_values.append((cpu, memory))
            else:
                row["reason"] = "Repeated aggregate metric vector"
        except (KeyError, TypeError, ValueError, StopIteration) as exc:
            row["reason"] = str(exc)
        timeline.append(row)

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
        "resource_summary_available": available,
        "analysis_integrity_issues": issues,
        "active_interval_epoch_s": [start, end], "active_duration_s": active,
        "clock_wall_minus_monotonic_s": wall_elapsed - elapsed,
        "clock_consistency_tolerance_s": 1,
        "collection_attempts_total": len(samples),
        "collection_attempts_in_active_interval": in_window,
        "complete_aggregate_observations": complete_count,
        "distinct_eligible_aggregates": len(distinct_values),
        "in_window_exclusion_reasons": dict(exclusions),
        "sampled_total_cpu_cores": {"mean": means[0], "maximum": maxima[0]},
        "sampled_total_working_set_mib": {"mean": means[1], "maximum": maxima[1]},
        "interpretation": "Distinct complete snapshot summaries; not exact time averages or physical peaks. Comparison eligibility requires protocol review.",
        "input_sha256": {name: hashlib.sha256(path.read_bytes()).hexdigest()
                         for name, path in files.items() if path.is_file()},
        "analysis_script_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        "protocol_sha256": (hashlib.sha256((ROOT / "docs/protocol.md").read_bytes()).hexdigest()
                            if (ROOT / "docs/protocol.md").is_file() else None),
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
        print(json.dumps(summary, indent=2, allow_nan=False))
        return 0 if summary["resource_summary_available"] else 1
    except (OSError, KeyError, TypeError, ValueError) as exc:
        print(f"Resource analysis failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
