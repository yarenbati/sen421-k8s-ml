"""One local, fixed-replica Locust pilot with resource evidence. No ML imports."""

import argparse
import csv
import hashlib
import json
import math
import os
import re
import signal
import statistics
import subprocess
import sys
import time
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

ROOT = Path(__file__).resolve().parents[1]
PROTOCOL_VERSION = 2
CONTEXT = "kind-sen421"
NODE = "sen421-control-plane"
SELECTOR = "app.kubernetes.io/name=sentiment-api"
KUBE = ["kubectl", "--context", CONTEXT, "--request-timeout=10s"]
CGROUP_READ = """
for name in memory.current memory.peak memory.max memory.events memory.stat cpu.max cpu.stat; do
  printf 'FILE %s\\n' "$name"
  cat "/sys/fs/cgroup/$name" || exit 1
done
printf 'FILE self.cgroup\\n'
cat /proc/self/cgroup
"""


def utc_now():
    return datetime.now(timezone.utc).isoformat()


def write_json(path, data):
    path.write_text(json.dumps(data, indent=2, allow_nan=False) + "\n", encoding="utf-8")


def command(args, output=None, timeout=20):
    result = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, timeout=timeout)
    if output is not None:
        output.write_text(result.stdout)
        if result.stderr:
            output.with_name(output.name + ".stderr.txt").write_text(result.stderr)
    if result.returncode:
        raise RuntimeError(f"Command failed ({result.returncode}): {' '.join(map(str, args))}: {result.stderr[-1500:]}")
    return result.stdout


def get_json(args, output=None):
    return json.loads(command(args, output))


def cgroup_snapshot(prefix, memory_limit, cpu_limit, output):
    text = command(prefix + ["sh", "-c", CGROUP_READ])
    files = {}
    key = None
    for line in text.splitlines():
        if line.startswith("FILE "):
            key = line[5:]
            files[key] = ""
        elif key is not None:
            files[key] += line + "\n"
    files = {key: value.strip() for key, value in files.items()}
    write_json(output, {"collected_at": utc_now(), "files": files})
    if files.get("memory.max") != str(memory_limit):
        raise RuntimeError(f"Unexpected cgroup memory scope at {output.name}: {files.get('memory.max')}")
    quota, period = files["cpu.max"].split()
    if quota == "max" or not math.isclose(int(quota) / int(period), cpu_limit):
        raise RuntimeError(f"Unexpected CPU quota at {output.name}: {files['cpu.max']}")
    for name in ("memory.current", "memory.peak"):
        int(files[name])
    counters(files["memory.events"])
    counters(files["cpu.stat"])
    return files


def counters(text):
    return {key: int(value) for key, value in (line.split() for line in text.splitlines())}


def stable_pods(data, expected_replicas):
    pods = data["items"]
    if len(pods) != expected_replicas:
        raise RuntimeError(f"Expected {expected_replicas} API pods, found {len(pods)}")
    identities = {}
    for pod in pods:
        name = pod["metadata"]["name"]
        status = pod.get("status", {})
        if pod["metadata"].get("deletionTimestamp") or status.get("phase") != "Running":
            raise RuntimeError(f"API pod is not stably Running: {name}")
        if not any(c.get("type") == "Ready" and c.get("status") == "True" for c in status.get("conditions", [])):
            raise RuntimeError(f"API pod is not Ready: {name}")
        container = next(c for c in status["containerStatuses"] if c["name"] == "api")
        if container["restartCount"] != 0:
            raise RuntimeError(f"Pilot requires zero initial/current restarts: {name}")
        identities[name] = {"uid": pod["metadata"]["uid"], "container_id": container["containerID"], "image_id": container["imageID"]}
    return identities


def quantity(value):
    match = re.fullmatch(r"([0-9]+(?:\.[0-9]+)?)([A-Za-z]*)", value)
    if not match:
        raise ValueError(f"Unsupported metric quantity: {value}")
    factors = {"": 1, "n": 1e-9, "u": 1e-6, "m": 1e-3, "k": 1e3, "K": 1e3, "M": 1e6, "G": 1e9, "Ki": 1024, "Mi": 1024**2, "Gi": 1024**3, "Ti": 1024**4}
    return float(match[1]) * factors[match[2]]


def metric_rows(metrics, expected_names):
    by_name = {item["metadata"]["name"]: item for item in metrics["items"]}
    rows = {}
    for name in expected_names:
        item = by_name[name]
        stamp = datetime.fromisoformat(item["timestamp"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        if not -10 <= age <= 45:
            raise RuntimeError(f"Metrics timestamp age out of range for {name}: {age:.1f}s")
        container = next(c for c in item["containers"] if c["name"] == "api")
        if not item.get("window"):
            raise RuntimeError(f"Missing metric window: {name}")
        rows[name] = {"timestamp": item["timestamp"], "cpu_cores": quantity(container["usage"]["cpu"]), "working_set_mib": quantity(container["usage"]["memory"]) / 1024**2}
    return rows


def percentile(values, fraction):
    ordered = sorted(values)
    index = (len(ordered) - 1) * fraction
    lower = int(index)
    upper = min(lower + 1, len(ordered) - 1)
    return ordered[lower] + (ordered[upper] - ordered[lower]) * (index - lower)


def finish_child(child):
    if child is not None and child.poll() is None:
        child.send_signal(signal.SIGINT)
        try:
            child.wait(timeout=35)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)


def request_accounting_issues(rows, timing):
    """Reconcile task attempts with logged completions, including shutdown."""
    issues = []
    if timing.get("request_accounting_version") != 1:
        return ["Missing request-attempt accounting version"]
    started = timing.get("request_attempts_started")
    recorded = timing.get("request_attempts_recorded")
    pending = timing.get("unresolved_request_attempts")
    if (type(started) is not int or started < 0 or type(recorded) is not int
            or recorded < 0 or not isinstance(pending, dict)):
        return ["Malformed request-attempt counters"]
    ids = [row.get("attempt_id") for row in rows]
    if any(type(value) is not int or value < 1 for value in ids):
        issues.append("Missing or invalid request attempt IDs")
    elif len(set(ids)) != len(ids) or any(value > started for value in ids):
        issues.append("Duplicate or out-of-range request attempt IDs")
    if recorded != len(rows) or started != recorded + len(pending):
        issues.append("Started attempts and recorded/pending requests do not reconcile")
    if pending:
        issues.append(f"Request attempts without a completion record: {len(pending)}")
    return issues


def run(args, output):
    if not args.locust_python.is_file():
        raise RuntimeError(f"Locust Python not found: {args.locust_python}. Follow docs/load_pilot.md.")
    version = command([str(args.locust_python), "-c", "from importlib.metadata import version; print(version('locust'))"]).strip()
    if version != "2.47.0":
        raise RuntimeError(f"Expected Locust 2.47.0, got {version}")
    command([str(args.locust_python), "-m", "pip", "check"], output / "load_pip_check.txt")
    command([str(args.locust_python), "-m", "pip", "freeze"], output / "load_requirements.snapshot.txt")
    command([str(args.locust_python), "--version"], output / "load_python_version.txt")
    command(["git", "rev-parse", "HEAD"], output / "source_commit.txt")
    command(["git", "status", "--short"], output / "source_status.txt")
    files = ["requirements.load.txt", "load/locustfile.py", "load/workload.json", "scripts/run_load_pilot.py"]
    hashes = {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files}

    deployment = get_json(KUBE + ["-n", "sen421", "get", "deployment/sentiment-api", "-o", "json"], output / "deployment_before.json")
    if deployment["spec"].get("replicas", 1) != args.replicas:
        raise RuntimeError(f"Set the API replica count to {args.replicas} and wait for readiness first.")
    hpas = get_json(KUBE + ["-n", "sen421", "get", "hpa", "-o", "json"], output / "hpas_before.json")
    if any(hpa["spec"]["scaleTargetRef"].get("name") == "sentiment-api" for hpa in hpas["items"]):
        raise RuntimeError("This fixed-replica pilot requires no HPA targeting sentiment-api.")
    service = get_json(KUBE + ["-n", "sen421", "get", "service/sentiment-api", "-o", "json"], output / "service_before.json")
    if service["spec"]["type"] != "NodePort" or not any(p.get("nodePort") == 30080 for p in service["spec"]["ports"]):
        raise RuntimeError("Expected the project's NodePort 30080 Service.")
    before = get_json(KUBE + ["-n", "sen421", "get", "pods", "-l", SELECTOR, "-o", "json"], output / "pods_before.json")
    identities = stable_pods(before, args.replicas)
    names = sorted(identities)
    get_json(KUBE + ["get", "node", NODE, "-o", "json"], output / "node.json")
    node_limits = get_json(["docker", "inspect", NODE, "--format", "{{json .HostConfig}}"])
    limits = {key: node_limits[key] for key in ("NanoCpus", "Memory", "MemorySwap")}
    write_json(output / "node_limits.json", limits)
    if limits != {"NanoCpus": 6000000000, "Memory": 6442450944, "MemorySwap": 6442450944}:
        raise RuntimeError(f"Node budget differs from the recorded 6 CPU / 6 GiB lab budget: {limits}")

    before_groups = {"node": cgroup_snapshot(["docker", "exec", NODE], 6 * 1024**3, 6, output / "node_cgroup_before.json")}
    for name in names:
        before_groups[name] = cgroup_snapshot(KUBE + ["-n", "sen421", "exec", name, "-c", "api", "--"], 1536 * 1024**2, 1, output / f"{name}_cgroup_before.json")
    workload = json.loads((ROOT / "load/workload.json").read_text())
    metadata = {"created_at": utc_now(), "protocol_version": PROTOCOL_VERSION, "classification_version": 1, "request_accounting_version": 1, "timing_policy": "monotonic duration from test_start; request drain recorded separately", "source_hashes": hashes, "locust_version": version, "host": args.host, "replicas": args.replicas, "users": args.users, "spawn_rate_per_s": args.users, "requested_run_time_s": args.seconds, "stop_timeout_s": 30, "sample_interval_s": args.sample_seconds, "connection_policy": "close per request", "load_model": "closed loop, zero think time", "workload": workload, "request_payload": {"text": workload["text_unit"] * workload["repetitions"]}, "expected_pods": identities, "explicit_load_warmup_s": 0, "node_limits": limits}
    write_json(output / "metadata.json", metadata)

    locust_args = [str(args.locust_python), "-m", "locust", "-f", str(ROOT / "load/locustfile.py"), "--host", args.host, "--headless", "--users", str(args.users), "--spawn-rate", str(args.users), "--run-time", "0", "--pilot-duration", str(args.seconds), "--stop-timeout", "30", "--only-summary", "--exit-code-on-error", "1", "--csv", str(output / "locust"), "--csv-full-history", "--html", str(output / "report.html")]
    write_json(output / "locust_command.json", locust_args)
    env = {key: value for key, value in os.environ.items() if not key.startswith("LOCUST_")}
    env.update(SEN421_LOAD_OUTPUT=str(output), SEN421_EXPECTED_PODS=json.dumps(names), PYTHONUNBUFFERED="1")
    samples = []
    resource_collection_issues = []
    started = time.perf_counter()
    child = None
    print(f"Starting {args.users} users against {args.replicas} pods for {args.seconds}s...", flush=True)
    try:
        with (output / "locust_console.log").open("w") as console, (output / "resource_samples.jsonl").open("w", buffering=1) as sample_file:
            child = subprocess.Popen(locust_args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL, stdout=console, stderr=subprocess.STDOUT)
            next_sample = started
            while child.poll() is None:
                now = time.perf_counter()
                if now - started > args.seconds + 65:
                    raise TimeoutError("Locust exceeded the run-time/startup/drain allowance")
                if now >= next_sample:
                    sample = {"parsed_api_metrics": {}}
                    try:
                        metrics = get_json(KUBE + ["get", "--raw", "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"])
                        sample["pod_metrics"] = metrics
                        sample["parsed_api_metrics"] = metric_rows(metrics, names)
                        sample["node_docker_stats"] = get_json(["docker", "stats", "--no-stream", "--format", "{{json .}}", NODE])
                    except Exception as exc:
                        sample["collection_error"] = f"{type(exc).__name__}: {exc}"
                        resource_collection_issues.append(f"Resource collection failed: {sample['collection_error']}")
                    sample.update(collected_at=utc_now(), elapsed_monitor_s=time.perf_counter() - started,
                                  collection_s=time.perf_counter() - now)
                    sample_file.write(json.dumps(sample, allow_nan=False) + "\n")
                    samples.append(sample)
                    print(f"  Resource sample {len(samples)} saved ({sample['elapsed_monitor_s']:.1f}s).", flush=True)
                    next_sample = max(next_sample + args.sample_seconds, time.perf_counter() + 0.1)
                time.sleep(0.1)
            exit_code = child.wait()
    finally:
        finish_child(child)

    request_issues, configuration_issues, functional_issues, diagnostic_issues = [], [], [], []
    resource_issues = list(dict.fromkeys(resource_collection_issues))

    def capture(label, callback, issues):
        try:
            return callback()
        except Exception as exc:
            issues.append(f"{label}: {type(exc).__name__}: {exc}")
            return None

    after = capture("Final pod state unavailable", lambda: get_json(
        KUBE + ["-n", "sen421", "get", "pods", "-l", SELECTOR, "-o", "json"],
        output / "pods_after.json"), configuration_issues)
    deployment_after = capture("Final Deployment unavailable", lambda: get_json(
        KUBE + ["-n", "sen421", "get", "deployment/sentiment-api", "-o", "json"],
        output / "deployment_after.json"), configuration_issues)
    hpas_after = capture("Final HPA state unavailable", lambda: get_json(
        KUBE + ["-n", "sen421", "get", "hpa", "-o", "json"],
        output / "hpas_after.json"), configuration_issues)
    if deployment_after is not None and (
            deployment_after.get("metadata", {}).get("uid") != deployment.get("metadata", {}).get("uid")
            or deployment_after["spec"].get("template") != deployment["spec"].get("template")
            or deployment_after["spec"].get("replicas", 1) != args.replicas):
        configuration_issues.append("Deployment identity, template, or requested replicas changed")
    if hpas_after is not None and any(h["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
                                     for h in hpas_after["items"]):
        configuration_issues.append("HPA became active during the fixed-replica run")
    final_identities = {}
    if after is not None:
        try:
            if stable_pods(after, args.replicas) != identities:
                functional_issues.append("API pod/container identities changed during the run")
        except (RuntimeError, KeyError, StopIteration) as exc:
            functional_issues.append(f"API pod health/restart issue at the end: {exc}")
        for pod in after["items"]:
            container = next((c for c in pod.get("status", {}).get("containerStatuses", [])
                              if c["name"] == "api"), None)
            if container:
                name = pod["metadata"]["name"]
                final_identities[name] = {"uid": pod["metadata"]["uid"],
                    "container_id": container.get("containerID"), "image_id": container.get("imageID")}
                if container.get("imageID") and container["imageID"] not in {v["image_id"] for v in identities.values()}:
                    configuration_issues.append(f"Runtime API image changed: {name}")
    after_groups = {"node": capture("Node cgroup snapshot unavailable", lambda: cgroup_snapshot(
        ["docker", "exec", NODE], 6 * 1024**3, 6, output / "node_cgroup_after.json"), resource_issues)}
    for name in names:
        after_groups[name] = capture(f"API cgroup snapshot unavailable: {name}", lambda name=name: cgroup_snapshot(
            KUBE + ["-n", "sen421", "exec", name, "-c", "api", "--"],
            1536 * 1024**2, 1, output / f"{name}_cgroup_after.json"), resource_issues)
    capture("Events unavailable", lambda: command(KUBE + ["-n", "sen421", "get", "events", "-o", "json"],
            output / "events_after.json"), diagnostic_issues)
    capture("API logs unavailable", lambda: command(KUBE + ["-n", "sen421", "logs", "-l", SELECTOR,
            "--all-containers", "--prefix", "--timestamps", "--tail=60"], output / "api_logs_after.txt"), diagnostic_issues)

    rows = [json.loads(line) for line in (output / "requests.jsonl").read_text().splitlines()]
    timing = json.loads((output / "client_timing.json").read_text())
    with (output / "locust_stats.csv").open(newline="") as handle:
        aggregate = next(row for row in csv.DictReader(handle) if row["Name"] == "Aggregated")
    errors = sum(not row["success"] for row in rows)
    request_issues.extend(request_accounting_issues(rows, timing))
    if exit_code != (1 if errors else 0):
        request_issues.append(f"Unexpected Locust exit code: {exit_code}")
    exceptions_file = output / "locust_exceptions.csv"
    if exceptions_file.is_file():
        with exceptions_file.open(newline="") as handle:
            if any(csv.DictReader(handle)):
                request_issues.append("Locust task exceptions occurred; inspect locust_exceptions.csv")
    if not rows or len(rows) != timing["locust_request_count"] or errors != timing["locust_failure_count"]:
        request_issues.append("Raw request log and Locust statistics are empty or inconsistent")
    # CSV files are periodic snapshots and can lag the final drained requests.
    if int(aggregate["Request Count"]) > len(rows) or int(aggregate["Failure Count"]) > errors:
        request_issues.append("Periodic CSV counts exceed final request counts")
    if errors:
        functional_issues.append(f"{errors} HTTP/semantic request failures")
    pod_counts = Counter(row["pod_name"] for row in rows if row["success"])
    if set(pod_counts) != set(names):
        functional_issues.append("Not every expected pod served a validated request")
    if timing["requested_users"] != args.users or timing["requested_run_time_s"] != args.seconds:
        request_issues.append("Effective Locust settings differ from requested settings")
    if timing.get("protocol_version") != PROTOCOL_VERSION or timing.get("native_run_time_s") != 0:
        request_issues.append("Client timing protocol or native timer configuration differs")
    timer_stop = timing.get("pilot_timer_stop_requested_s")
    active = timing.get("active_generation_s")
    drain = timing.get("drain_s")
    if not timing.get("pilot_timer_fired") or timer_stop is None:
        request_issues.append("Pilot timer did not initiate the stop")
    elif not args.seconds <= timer_stop <= args.seconds + 1:
        request_issues.append("Monotonic pilot timer stopped early or over 1s late")
    if active is None or not args.seconds <= active <= args.seconds + 1:
        request_issues.append("Active generation duration differs from the aligned pilot window")
    if drain is None or not 0 <= drain <= 35:
        request_issues.append("Request drain exceeded its allowance")
    if active is not None and drain is not None and not math.isclose(active + drain, timing["elapsed_test_to_stop_s"], abs_tol=0.01):
        request_issues.append("Active window and drain do not reconcile with total duration")
    if timing["locust_cpu_warning_emitted"]:
        request_issues.append("Locust reported high load-generator CPU usage")
    if len(samples) < 2:
        resource_issues.append("Insufficient resource samples")
    gaps = [b["elapsed_monitor_s"] - a["elapsed_monitor_s"] for a, b in zip(samples, samples[1:])]
    if gaps and max(gaps) > max(20, args.sample_seconds * 2 + 5):
        resource_issues.append("Resource collection gap exceeded the pilot allowance")

    group_results = {}
    for name in before_groups:
        first, last = before_groups[name], after_groups[name]
        if last is None or (name != "node" and final_identities.get(name) != identities[name]):
            resource_issues.append(f"Cgroup comparison unavailable or container identity changed: {name}")
            group_results[name] = {"comparison_valid": False}
            continue
        initial_events, final_events = counters(first["memory.events"]), counters(last["memory.events"])
        event_delta = {key: final_events[key] - initial_events.get(key, 0) for key in final_events}
        cpu_first, cpu_last = counters(first["cpu.stat"]), counters(last["cpu.stat"])
        comparison_valid = not (any(value < 0 for value in event_delta.values())
            or int(last["memory.peak"]) < int(first["memory.peak"])
            or cpu_last["usage_usec"] < cpu_first["usage_usec"]
            or cpu_last.get("throttled_usec", 0) < cpu_first.get("throttled_usec", 0))
        if not comparison_valid:
            resource_issues.append(f"Cgroup counters reset or scope changed: {name}")
            group_results[name] = {"comparison_valid": False}
            continue
        if any(event_delta.get(key, 0) > 0 for key in ("oom", "oom_kill", "oom_group_kill")):
            functional_issues.append(f"OOM activity observed: {name}")
        group_results[name] = {"comparison_valid": True, "memory_events_delta": event_delta, "lifetime_peak_before_mib": int(first["memory.peak"]) / 1024**2, "lifetime_peak_after_mib": int(last["memory.peak"]) / 1024**2, "cpu_usage_delta_s": (cpu_last["usage_usec"] - cpu_first["usage_usec"]) / 1e6, "cpu_throttled_delta_s": (cpu_last.get("throttled_usec", 0) - cpu_first.get("throttled_usec", 0)) / 1e6}
    metric_summary = {}
    for name in names:
        observed = [sample["parsed_api_metrics"][name] for sample in samples if name in sample["parsed_api_metrics"]]
        unique = len({item["timestamp"] for item in observed})
        if unique < 2:
            resource_issues.append(f"No repeated metric updates observed for {name}")
        metric_summary[name] = {"distinct_metric_timestamps": unique, "sampled_max_cpu_cores": max((item["cpu_cores"] for item in observed), default=None), "sampled_max_working_set_mib": max((item["working_set_mib"] for item in observed), default=None)}
    latencies = [row["response_time_ms"] for row in rows if row["success"]]
    latency_summary = {"n": len(latencies)}
    if latencies:
        latency_summary.update(mean=statistics.mean(latencies), median=statistics.median(latencies), p95_linear=percentile(latencies, 0.95), maximum=max(latencies))
    elapsed = timing["elapsed_test_to_stop_s"]
    measurement_issues = request_issues + configuration_issues + resource_issues
    request_valid = not request_issues and not configuration_issues
    resource_valid = request_valid and not resource_issues
    return {"complete": True, "protocol_version": PROTOCOL_VERSION, "classification_version": 1, "valid": not measurement_issues, "measurement_issues": measurement_issues, "request_measurements_valid": request_valid, "resource_measurements_valid": resource_valid, "functional_success": request_valid and not functional_issues, "functional_issues": functional_issues, "diagnostic_issues": diagnostic_issues, "failures": measurement_issues, "locust_exit_code": exit_code, "requests": len(rows), "errors": errors, "request_failure_rate": errors / len(rows) if rows else None, "successful_request_latency_ms": latency_summary, "completed_requests_per_s_including_drain": len(rows) / elapsed, "successful_requests_per_s_including_drain": len(latencies) / elapsed, "requests_per_pod": dict(sorted(pod_counts.items())), "client_timing": timing, "periodic_csv_request_count": int(aggregate["Request Count"]), "periodic_csv_failure_count": int(aggregate["Failure Count"]), "resource_samples": len(samples), "largest_sample_gap_s": max(gaps, default=0), "sampled_api_metrics": metric_summary, "cgroup_observations": group_results, "evidence_dir": str(output)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users", type=int, default=6)
    parser.add_argument("--seconds", type=int, default=180)
    parser.add_argument("--replicas", type=int, default=3)
    parser.add_argument("--sample-seconds", type=float, default=5)
    parser.add_argument("--host", default="http://127.0.0.1:8081")
    parser.add_argument("--locust-python", type=Path, default=Path.home() / "tools/sen421/locust-venv/bin/python")
    args = parser.parse_args()
    parsed_host = urlsplit(args.host)
    if min(args.users, args.seconds, args.replicas) < 1 or args.sample_seconds < 1:
        parser.error("Counts/duration must be positive; sampling interval must be at least 1 second")
    if parsed_host.scheme != "http" or parsed_host.hostname != "127.0.0.1" or parsed_host.path not in ("", "/") or parsed_host.query or parsed_host.fragment or parsed_host.username:
        parser.error("This pilot expects an HTTP loopback URL such as http://127.0.0.1:8080")
    output = ROOT / "results/preliminary/load_pilot" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8])
    output.mkdir(parents=True)
    write_json(output / "summary.json", {"complete": False, "protocol_version": PROTOCOL_VERSION, "valid": False})
    print(f"Results: {output}", flush=True)
    try:
        summary = run(args, output)
    except (Exception, KeyboardInterrupt) as exc:
        summary = {"complete": False, "protocol_version": PROTOCOL_VERSION, "classification_version": 1, "valid": False, "request_measurements_valid": False, "resource_measurements_valid": False, "functional_success": False, "measurement_issues": [f"{type(exc).__name__}: {exc}"], "functional_issues": [], "error": f"{type(exc).__name__}: {exc}", "evidence_dir": str(output)}
    write_json(output / "summary.json", summary)
    print(json.dumps(summary, indent=2, allow_nan=False), flush=True)
    return 0 if summary["valid"] and summary.get("functional_success", False) else 1


if __name__ == "__main__":
    sys.exit(main())
