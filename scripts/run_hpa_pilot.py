"""Record one local HPA cycle: idle, bounded load, and observed idle return."""

import argparse
import csv
import hashlib
import json
import math
import os
import statistics
import subprocess
import sys
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

from run_load_pilot import (
    ROOT, KUBE, NODE, SELECTOR, cgroup_snapshot, command, counters,
    finish_child, get_json, percentile, quantity, utc_now, write_json, request_accounting_issues,
)

PROTOCOL = "hpa-pilot-1"
POD_METRICS = "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"
API = ["-n", "sen421"]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ready(pod):
    return (not pod["metadata"].get("deletionTimestamp")
            and pod.get("status", {}).get("phase") == "Running"
            and any(c.get("type") == "Ready" and c.get("status") == "True"
                    for c in pod.get("status", {}).get("conditions", [])))


def api_container(pod):
    return next((c for c in pod.get("status", {}).get("containerStatuses", [])
                 if c["name"] == "api"), None)


def cpu_utilization(hpa):
    for metric in hpa.get("status", {}).get("currentMetrics", []):
        resource = metric.get("resource", {})
        if metric.get("type") == "Resource" and resource.get("name") == "cpu":
            return resource.get("current", {}).get("averageUtilization")
    return None


def metric_readings(data, names):
    readings, unavailable = {}, {}
    by_name = {row["metadata"]["name"]: row for row in data["items"]}
    for name in names:
        row = by_name.get(name)
        if row is None:
            unavailable[name] = "not yet available"
            continue
        stamp = datetime.fromisoformat(row["timestamp"].replace("Z", "+00:00"))
        age = (datetime.now(timezone.utc) - stamp).total_seconds()
        if not -10 <= age <= 45:
            unavailable[name] = f"timestamp age {age:.3f}s"
            continue
        container = next((c for c in row.get("containers", []) if c["name"] == "api"), None)
        if container is None or not row.get("window"):
            unavailable[name] = "missing api container or metric window"
            continue
        readings[name] = {
            "timestamp": row["timestamp"], "window": row["window"], "age_s": age,
            "cpu_cores": quantity(container["usage"]["cpu"]),
            "working_set_mib": quantity(container["usage"]["memory"]) / 1024**2,
        }
    return readings, unavailable


def idle_state(frame):
    status = frame["hpa"].get("status", {})
    conditions = {c["type"]: c["status"] for c in status.get("conditions", [])}
    return (
        frame["deployment"]["spec"].get("replicas") == 1
        and frame["deployment"].get("status", {}).get("availableReplicas", 0) == 1
        and status.get("desiredReplicas") == 1
        and status.get("currentReplicas") == 1
        and frame["state"]["ready_pods"] == 1
        and frame["state"]["total_pod_objects"] == 1
        and cpu_utilization(frame["hpa"]) is not None
        and cpu_utilization(frame["hpa"]) < 60
        and conditions.get("AbleToScale") == "True"
        and conditions.get("ScalingActive") == "True"
        and not frame["unavailable_metrics"]
    )


class Observer:
    def __init__(self, output, hpa, deployment, seed):
        self.output = output
        self.hpa_uid = hpa["metadata"]["uid"]
        self.hpa_spec = hpa["spec"]
        self.template = deployment["spec"]["template"]
        self.deployment_uid = deployment["metadata"]["uid"]
        owner = next(o for o in seed["metadata"]["ownerReferences"] if o.get("controller"))
        require(owner["kind"] == "ReplicaSet", "Expected a ReplicaSet-owned seed pod")
        self.rs_uid = owner["uid"]
        self.prefix = owner["name"] + "-"
        self.image_id = api_container(seed)["imageID"]
        self.pods = {}
        self.samples = []
        self.operational_issues = set()
        self.started = time.perf_counter()
        self.last_printed = -100.0
        self.last_state = None
        (output / "node_cgroups").mkdir()

    def collect(self, phase, stream):
        start = time.perf_counter()
        hpa = get_json(KUBE + API + ["get", "hpa/sentiment-api", "-o", "json"])
        deployment = get_json(KUBE + API + ["get", "deployment/sentiment-api", "-o", "json"])
        pod_list = get_json(KUBE + API + ["get", "pods", "-l", SELECTOR, "-o", "json"])
        observed_at = time.perf_counter()
        metrics = get_json(KUBE + ["get", "--raw", POD_METRICS])
        node_stats = get_json(["docker", "stats", "--no-stream", "--format", "{{json .}}", NODE])
        group_path = self.output / "node_cgroups" / f"sample_{len(self.samples):04d}.json"
        node_group = cgroup_snapshot(["docker", "exec", NODE], 6 * 1024**3, 6, group_path)
        require(hpa["metadata"]["uid"] == self.hpa_uid and hpa["spec"] == self.hpa_spec,
                "HPA object/specification changed during the pilot")
        require(deployment["metadata"]["uid"] == self.deployment_uid
                and deployment["spec"]["template"] == self.template,
                "Deployment identity or pod template changed during the pilot")
        require(1 <= deployment["spec"].get("replicas", 0) <= 3,
                "Deployment desired replicas left the configured 1-3 range")
        ready_names = []
        for pod in pod_list["items"]:
            metadata, status = pod["metadata"], pod.get("status", {})
            name = metadata["name"]
            require(name.startswith(self.prefix), f"Unexpected ReplicaSet pod name: {name}")
            require(any(o.get("controller") and o.get("kind") == "ReplicaSet"
                        and o.get("uid") == self.rs_uid for o in metadata.get("ownerReferences", [])),
                    f"Unexpected pod owner: {name}")
            pod_spec = next(c for c in pod["spec"]["containers"] if c["name"] == "api")
            expected_spec = next(c for c in self.template["spec"]["containers"] if c["name"] == "api")
            require(all(pod_spec.get(k) == expected_spec.get(k)
                        for k in ("image", "resources", "command", "args", "env")),
                    f"API container workload or resource specification changed: {name}")
            known = self.pods.setdefault(name, {
                "uid": metadata["uid"], "created_at": metadata.get("creationTimestamp"),
                "first_seen_at_utc": utc_now(), "first_seen_monitor_s": observed_at - self.started,
                "last_seen_monitor_s": None, "ever_ready": False,
                "max_observed_restarts": 0, "container_ids": [], "image_ids": [],
            })
            require(known["uid"] == metadata["uid"], f"Pod name reused with another UID: {name}")
            known["last_seen_monitor_s"] = observed_at - self.started
            if ready(pod):
                known["ever_ready"] = True
                ready_names.append(name)
            container = api_container(pod)
            if container:
                known["max_observed_restarts"] = max(known["max_observed_restarts"], container.get("restartCount", 0))
                if known["max_observed_restarts"]:
                    self.operational_issues.add(f"Container restart observed: {name}")
                for field, target in (("containerID", "container_ids"), ("imageID", "image_ids")):
                    value = container.get(field)
                    if value and value not in known[target]:
                        known[target].append(value)
                if container.get("imageID") and container["imageID"] != self.image_id:
                    self.operational_issues.add(f"Resolved image differs from seed pod: {name}")
                if len(known["container_ids"]) > 1:
                    self.operational_issues.add(f"Container identity changed inside pod: {name}")
                for state_key in ("state", "lastState"):
                    if container.get(state_key, {}).get("terminated", {}).get("reason") == "OOMKilled":
                        self.operational_issues.add(f"OOMKilled container observed: {name}")
            if status.get("phase") == "Failed":
                self.operational_issues.add(f"Failed pod observed: {name}")
        readings, unavailable = metric_readings(metrics, ready_names)
        state = {
            "deployment_desired": deployment["spec"].get("replicas"),
            "hpa_current": hpa.get("status", {}).get("currentReplicas"),
            "hpa_desired": hpa.get("status", {}).get("desiredReplicas"),
            "hpa_cpu_utilization_percent": cpu_utilization(hpa),
            "ready_pods": len(ready_names), "total_pod_objects": len(pod_list["items"]),
            "terminating_pods": sum(bool(p["metadata"].get("deletionTimestamp")) for p in pod_list["items"]),
        }
        frame = {
            "phase": phase, "collected_at_utc": utc_now(),
            "state_observed_at_perf_counter_s": observed_at,
            "elapsed_monitor_s": observed_at - self.started,
            "collection_s": time.perf_counter() - start,
            "state": state, "hpa": hpa, "deployment": deployment, "pods": pod_list,
            "pod_metrics": metrics, "parsed_api_metrics": readings,
            "unavailable_metrics": unavailable, "node_docker_stats": node_stats,
            "node_cgroup_file": str(group_path.relative_to(self.output)),
        }
        self.samples.append(frame)
        stream.write(json.dumps(frame, allow_nan=False) + "\n")
        write_json(self.output / "observed_pods.json", self.pods)
        printable = (phase, state["hpa_desired"], state["ready_pods"], state["total_pod_objects"])
        if printable != self.last_state or observed_at - self.last_printed >= 15:
            print(f"  {phase}: desired={state['hpa_desired']}, Ready={state['ready_pods']}, "
                  f"pod objects={state['total_pod_objects']}, CPU={state['hpa_cpu_utilization_percent']}% "
                  f"({frame['elapsed_monitor_s']:.1f}s monitor time)", flush=True)
            self.last_printed, self.last_state = observed_at, printable
        return frame


def wait_next(start, interval):
    time.sleep(max(0.05, interval - (time.perf_counter() - start)))


def preflight(args, output):
    require(args.locust_python.is_file(), "Separate Locust environment is missing; see docs/load_pilot.md")
    version = command([str(args.locust_python), "-c", "from importlib.metadata import version; print(version('locust'))"]).strip()
    require(version == "2.47.0", f"Expected Locust 2.47.0, got {version}")
    for command_args, file in (
        ([str(args.locust_python), "-m", "pip", "check"], "load_pip_check.txt"),
        ([str(args.locust_python), "-m", "pip", "freeze"], "load_requirements.snapshot.txt"),
        ([str(args.locust_python), "--version"], "load_python_version.txt"),
        (["git", "rev-parse", "HEAD"], "source_commit.txt"),
        (["git", "status", "--short"], "source_status.txt"),
    ):
        command(command_args, output / file)
    hpas = get_json(KUBE + API + ["get", "hpa", "-o", "json"], output / "hpas_before.json")
    targets = [h for h in hpas["items"] if h["spec"]["scaleTargetRef"].get("name") == "sentiment-api"]
    require(len(targets) == 1 and targets[0]["metadata"]["name"] == "sentiment-api",
            "Exactly one HPA named sentiment-api must control the API Deployment")
    hpa = targets[0]
    spec = hpa["spec"]
    require(spec["scaleTargetRef"] == {"apiVersion": "apps/v1", "kind": "Deployment", "name": "sentiment-api"},
            "Unexpected HPA scale target")
    require(spec.get("minReplicas") == 1 and spec.get("maxReplicas") == 3, "Expected HPA bounds 1-3")
    require(spec.get("metrics") == [{"type": "Resource", "resource": {"name": "cpu", "target": {"type": "Utilization", "averageUtilization": 60}}}],
            "Expected only the configured 60% CPU utilization metric")
    for direction, window, value, period in (("scaleUp", 0, 2, 15), ("scaleDown", 60, 1, 30)):
        behavior = spec.get("behavior", {}).get(direction, {})
        require(behavior.get("stabilizationWindowSeconds") == window
                and behavior.get("selectPolicy") == "Max"
                and behavior.get("policies") == [{"type": "Pods", "value": value, "periodSeconds": period}],
                f"Unexpected {direction} behavior; apply the reviewed k8s/api-hpa.yaml")
    deployment = get_json(KUBE + API + ["get", "deployment/sentiment-api", "-o", "json"], output / "deployment_before.json")
    api = next(c for c in deployment["spec"]["template"]["spec"]["containers"] if c["name"] == "api")
    require(api["image"] == "sen421-ml:v1", "Expected the v1 experiment image")
    resources = api["resources"]
    require(quantity(resources["requests"]["cpu"]) == 1
            and quantity(resources["limits"]["cpu"]) == 1
            and quantity(resources["requests"]["memory"]) == 1024**3
            and quantity(resources["limits"]["memory"]) == 1536 * 1024**2,
            "API requests/limits differ from the fixed-replica baseline")
    pods = get_json(KUBE + API + ["get", "pods", "-l", SELECTOR, "-o", "json"], output / "pods_before.json")
    require(len(pods["items"]) == 1 and ready(pods["items"][0]), "Wait for exactly one Ready API pod and no Terminating pods")
    seed = pods["items"][0]
    require(api_container(seed)["restartCount"] == 0, "Initial API pod must have zero restarts")
    service = get_json(KUBE + API + ["get", "service/sentiment-api", "-o", "json"], output / "service_before.json")
    require(service["spec"]["type"] == "NodePort"
            and any(p.get("nodePort") == 30080 for p in service["spec"]["ports"]),
            "Expected the direct NodePort 30080 route")
    node_limits = get_json(["docker", "inspect", NODE, "--format", "{{json .HostConfig}}"])
    limits = {k: node_limits[k] for k in ("NanoCpus", "Memory", "MemorySwap")}
    require(limits == {"NanoCpus": 6000000000, "Memory": 6442450944, "MemorySwap": 6442450944},
            f"Outer node budget differs from 6 CPU / 6 GiB: {limits}")
    write_json(output / "node_limits.json", limits)
    get_json(KUBE + ["get", "node", NODE, "-o", "json"], output / "node_before.json")
    command(KUBE + API + ["describe", "hpa/sentiment-api"], output / "hpa_description_before.txt")
    get_json(KUBE + API + ["get", "events", "-o", "json"], output / "events_before.json")
    cgroup_snapshot(KUBE + API + ["exec", seed["metadata"]["name"], "-c", "api", "--"],
                    1536 * 1024**2, 1, output / "seed_cgroup_before.json")
    files = ["scripts/run_hpa_pilot.py", "scripts/run_load_pilot.py", "load/hpa_locustfile.py",
             "load/workload.json", "requirements.load.txt", "k8s/api-hpa.yaml"]
    write_json(output / "metadata.json", {
        "created_at_utc": utc_now(), "protocol_version": PROTOCOL, "timing_protocol_version": 2, "request_accounting_version": 1,
        "source_hashes": {name: hashlib.sha256((ROOT / name).read_bytes()).hexdigest() for name in files},
        "host": args.host, "users": args.users, "spawn_rate_per_s": args.users,
        "load_seconds": args.load_seconds, "baseline_seconds": args.baseline_seconds,
        "cooldown_timeout_s": args.cooldown_timeout, "idle_hold_seconds": args.idle_hold_seconds,
        "sample_seconds": args.sample_seconds, "explicit_load_warmup_s": 0,
        "load_model": "closed loop, zero think time", "connection_policy": "close per request",
        "hpa_spec": spec, "initial_pod": seed["metadata"], "node_limits": limits,
        "workload": json.loads((ROOT / "load/workload.json").read_text()),
    })
    return Observer(output, hpa, deployment, seed)


def run(args, output):
    observer = preflight(args, output)
    with (output / "resource_samples.jsonl").open("w", buffering=1) as stream:
        print(f"Baseline: observing one idle replica for at least {args.baseline_seconds}s...", flush=True)
        baseline_started = time.perf_counter()
        while True:
            poll = time.perf_counter()
            frame = observer.collect("baseline", stream)
            require(idle_state(frame), "Idle baseline is not stable, or its CPU metrics are missing/stale")
            if time.perf_counter() - baseline_started >= args.baseline_seconds:
                break
            wait_next(poll, args.sample_seconds)
        write_json(output / "idle_before.json", observer.samples[-1])

        load_args = [str(args.locust_python), "-m", "locust", "-f", str(ROOT / "load/hpa_locustfile.py"),
                     "--host", args.host, "--headless", "--users", str(args.users), "--spawn-rate", str(args.users),
                     "--run-time", "0", "--pilot-duration", str(args.load_seconds), "--stop-timeout", "30",
                     "--only-summary", "--exit-code-on-error", "1", "--csv", str(output / "locust"),
                     "--csv-full-history", "--html", str(output / "report.html")]
        write_json(output / "locust_command.json", load_args)
        env = {k: v for k, v in os.environ.items() if not k.startswith("LOCUST_")}
        env.update(SEN421_HPA_OUTPUT=str(output), SEN421_HPA_POD_PREFIX=observer.prefix, PYTHONUNBUFFERED="1")
        print(f"Load: {args.users} users for {args.load_seconds}s; HPA alone controls replicas...", flush=True)
        child = None
        launch = time.perf_counter()
        try:
            with (output / "locust_console.log").open("w") as console:
                child = subprocess.Popen(load_args, cwd=ROOT, env=env, stdin=subprocess.DEVNULL,
                                         stdout=console, stderr=subprocess.STDOUT)
                while child.poll() is None:
                    poll = time.perf_counter()
                    require(poll - launch <= args.load_seconds + 65, "Locust exceeded startup/duration/drain allowance")
                    observer.collect("load_process", stream)
                    wait_next(poll, args.sample_seconds)
                exit_code = child.wait()
        finally:
            finish_child(child)
        require((output / "client_timing.json").is_file(), "Locust did not write its final timing/counters")
        timing = json.loads((output / "client_timing.json").read_text())

        print(f"Cooldown: observing return to one idle pod, up to {args.cooldown_timeout}s...", flush=True)
        cooldown_started = time.perf_counter()
        idle_since = None
        returned = False
        while time.perf_counter() - cooldown_started <= args.cooldown_timeout:
            poll = time.perf_counter()
            frame = observer.collect("cooldown", stream)
            if idle_state(frame):
                if idle_since is None:
                    idle_since = frame["state_observed_at_perf_counter_s"]
                if frame["state_observed_at_perf_counter_s"] - idle_since >= args.idle_hold_seconds:
                    returned = True
                    break
            else:
                idle_since = None
            wait_next(poll, args.sample_seconds)
        write_json(output / "idle_after.json", observer.samples[-1])

    for kind, file in (("hpa/sentiment-api", "hpa_after.json"),
                       ("deployment/sentiment-api", "deployment_after.json"),
                       ("events", "events_after.json")):
        get_json(KUBE + API + ["get", kind, "-o", "json"], output / file)
    command(KUBE + API + ["describe", "hpa/sentiment-api"], output / "hpa_description_after.txt")
    command(KUBE + API + ["logs", "-l", SELECTOR, "--all-containers", "--prefix", "--timestamps", "--tail=60"],
            output / "api_logs_after.txt")
    return summarize(args, output, observer, timing, exit_code, returned)


def summarize(args, output, observer, timing, exit_code, returned):
    rows = [json.loads(line) for line in (output / "requests.jsonl").read_text().splitlines() if line]
    successful = [row for row in rows if row["success"]]
    errors = len(rows) - len(successful)
    quality = request_accounting_issues(rows, timing)
    operational = set(observer.operational_issues)
    if not rows or len(rows) != timing["locust_request_count"] or errors != timing["locust_failure_count"]:
        quality.append("Raw request counts and final Locust counters do not agree")
    if errors:
        operational.add(f"HTTP or semantic request failures: {errors}")
    if exit_code != (1 if errors else 0):
        quality.append(f"Unexpected Locust exit code: {exit_code}")
    exceptions_file = output / "locust_exceptions.csv"
    if exceptions_file.is_file():
        with exceptions_file.open(newline="") as handle:
            if any(csv.DictReader(handle)):
                quality.append("Locust task exceptions occurred; inspect locust_exceptions.csv")
    if timing.get("protocol_version") != PROTOCOL or timing.get("timing_protocol_version") != 2:
        quality.append("Unexpected client/timing protocol")
    for name in ("pilot_timer_stop_requested_s", "active_generation_s"):
        value = timing.get(name)
        if value is None or not args.load_seconds <= value <= args.load_seconds + 1:
            quality.append(f"Aligned timer/duration out of bounds: {name}")
    if not timing.get("pilot_timer_fired") or timing.get("native_run_time_s") != 0:
        quality.append("Custom timer did not exclusively initiate stopping")
    drain = timing.get("drain_s")
    if drain is None or not 0 <= drain <= 35:
        quality.append("Request drain out of bounds")
    if timing.get("active_generation_s") is not None and drain is not None:
        if not math.isclose(timing["active_generation_s"] + drain, timing["elapsed_test_to_stop_s"], abs_tol=0.01):
            quality.append("Active duration and drain do not reconcile")
    if timing["locust_cpu_warning_emitted"]:
        quality.append("Locust reported high CPU usage")
    if timing["requested_users"] != args.users or timing["requested_run_time_s"] != args.load_seconds:
        quality.append("Locust settings differ from requested workload")
    pod_counts = Counter(row["pod_name"] for row in successful)
    unknown = sorted(set(pod_counts) - set(observer.pods))
    if unknown:
        quality.append(f"Response backends absent from observed ReplicaSet pods: {unknown}")
    samples = observer.samples
    gaps = [b["elapsed_monitor_s"] - a["elapsed_monitor_s"] for a, b in zip(samples, samples[1:])]
    if len(samples) < 3 or max(gaps, default=0) > max(20, args.sample_seconds * 2 + 5):
        quality.append("Insufficient observations or an excessive collection gap")
    metrics = defaultdict(list)
    for sample in samples:
        for name, reading in sample["parsed_api_metrics"].items():
            metrics[name].append(reading)
    for name in pod_counts:
        if len({r["timestamp"] for r in metrics.get(name, [])}) < 2:
            quality.append(f"Insufficient fresh metric updates for responding pod: {name}")
    metric_summary = {name: {
        "distinct_metric_timestamps": len({r["timestamp"] for r in readings}),
        "sampled_max_cpu_cores": max(r["cpu_cores"] for r in readings),
        "sampled_max_working_set_mib": max(r["working_set_mib"] for r in readings),
    } for name, readings in metrics.items()}
    groups = [json.loads((output / s["node_cgroup_file"]).read_text())["files"] for s in samples]
    first_events, last_events = counters(groups[0]["memory.events"]), counters(groups[-1]["memory.events"])
    event_delta = {key: last_events[key] - first_events.get(key, 0) for key in last_events}
    for before, after in zip(groups, groups[1:]):
        before_events, after_events = counters(before["memory.events"]), counters(after["memory.events"])
        if (any(after_events[k] < before_events.get(k, 0) for k in after_events)
                or int(after["memory.peak"]) < int(before["memory.peak"])
                or counters(after["cpu.stat"])["usage_usec"] < counters(before["cpu.stat"])["usage_usec"]):
            quality.append("Outer node cgroup counters reset or scope changed")
            break
    if any(event_delta.get(k, 0) > 0 for k in ("oom", "oom_kill", "oom_group_kill")):
        operational.add("OOM activity recorded in the node's hierarchical memory counters")
    start = timing["test_started_at_perf_counter_s"]
    stop = start + timing["active_generation_s"]
    during_load = [s for s in samples if start <= s["state_observed_at_perf_counter_s"] <= stop]
    if not during_load:
        quality.append("No state observations inside the client active window")
    desired_up = [s for s in during_load if (s["state"]["hpa_desired"] or 0) >= 2]
    ready_up = [s for s in during_load if s["state"]["ready_pods"] >= 2]
    max_ready = [s for s in during_load if s["state"]["ready_pods"] >= 3]
    if not ready_up:
        operational.add("Did not observe at least two Ready API pods during active load")
    if not max_ready:
        operational.add("Did not observe the configured maximum of three Ready API pods during active load")
    if len(pod_counts) < 3:
        operational.add("Fewer than three observed API backends served validated requests")
    if not returned:
        operational.add("No stable return to one idle Ready pod within cooldown timeout")
    final_idle_streak = []
    for sample in reversed(samples):
        if sample["phase"] != "cooldown" or not idle_state(sample):
            break
        final_idle_streak.append(sample)
    idle_offset = (final_idle_streak[-1]["state_observed_at_perf_counter_s"]
                   - start - timing["elapsed_test_to_stop_s"]) if returned and final_idle_streak else None
    latency = {"n": len(successful)}
    if successful:
        values = [row["response_time_ms"] for row in successful]
        latency.update(mean=statistics.mean(values), median=statistics.median(values),
                       p95_linear=percentile(values, 0.95), maximum=max(values))
    with (output / "timeline.csv").open("w", newline="") as stream:
        writer = csv.DictWriter(stream, fieldnames=["phase", "monitor_s", "relative_to_load_start_s",
                                                   "deployment_desired", "hpa_current", "hpa_desired",
                                                   "hpa_cpu_utilization_percent", "ready_pods",
                                                   "total_pod_objects", "terminating_pods"])
        writer.writeheader()
        for sample in samples:
            writer.writerow(dict(phase=sample["phase"], monitor_s=sample["elapsed_monitor_s"],
                                 relative_to_load_start_s=sample["state_observed_at_perf_counter_s"] - start,
                                 **sample["state"]))
    return {
        "complete": True, "protocol_version": PROTOCOL, "valid": not quality,
        "measurement_issues": quality, "functional_success": not operational and not quality,
        "functional_issues": sorted(operational), "locust_exit_code": exit_code,
        "requests": len(rows), "errors": errors, "request_failure_rate": errors / len(rows) if rows else None,
        "successful_request_latency_ms": latency,
        "successful_requests_per_s_including_drain": len(successful) / timing["elapsed_test_to_stop_s"],
        "requests_per_pod": dict(sorted(pod_counts.items())), "client_timing": timing,
        "resource_samples": len(samples), "largest_sample_gap_s": max(gaps, default=0),
        "observed_peak_ready_pods": max(s["state"]["ready_pods"] for s in samples),
        "observed_peak_pod_objects": max(s["state"]["total_pod_objects"] for s in samples),
        "observed_scale_up": bool(ready_up), "observed_three_ready_during_load": bool(max_ready),
        "observed_stable_idle_return": returned,
        "first_observed_final_idle_streak_after_client_stop_s": idle_offset,
        "required_idle_hold_s": args.idle_hold_seconds,
        "first_observed_hpa_desired_above_one_offset_s": desired_up[0]["state_observed_at_perf_counter_s"] - start if desired_up else None,
        "first_observed_two_ready_offset_s": ready_up[0]["state_observed_at_perf_counter_s"] - start if ready_up else None,
        "first_observed_three_ready_offset_s": max_ready[0]["state_observed_at_perf_counter_s"] - start if max_ready else None,
        "sampled_api_metrics": metric_summary,
        "node_cgroup_observations": {
            "memory_events_delta": event_delta,
            "lifetime_peak_before_mib": int(groups[0]["memory.peak"]) / 1024**2,
            "lifetime_peak_after_mib": int(groups[-1]["memory.peak"]) / 1024**2,
        },
        "evidence_dir": str(output),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--users", type=int, default=6)
    parser.add_argument("--load-seconds", type=int, default=180)
    parser.add_argument("--baseline-seconds", type=int, default=30)
    parser.add_argument("--cooldown-timeout", type=int, default=180)
    parser.add_argument("--idle-hold-seconds", type=int, default=20)
    parser.add_argument("--sample-seconds", type=float, default=5)
    parser.add_argument("--host", default="http://127.0.0.1:8081")
    parser.add_argument("--locust-python", type=Path, default=Path.home() / "tools/sen421/locust-venv/bin/python")
    args = parser.parse_args()
    host = urlsplit(args.host)
    if (min(args.users, args.load_seconds, args.baseline_seconds, args.cooldown_timeout, args.idle_hold_seconds) < 1
            or not math.isfinite(args.sample_seconds) or args.sample_seconds < 1
            or args.cooldown_timeout < args.idle_hold_seconds):
        parser.error("Positive counts/durations and a sampling interval of at least 1s are required")
    if (host.scheme != "http" or host.hostname != "127.0.0.1" or host.path not in ("", "/")
            or host.query or host.fragment or host.username or host.password):
        parser.error("This pilot requires a local HTTP loopback URL")
    output = ROOT / "results/preliminary/hpa_pilot" / (datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ") + "-" + uuid4().hex[:8])
    output.mkdir(parents=True)
    write_json(output / "summary.json", {"complete": False, "protocol_version": PROTOCOL, "valid": False, "functional_success": False})
    print(f"Results: {output}", flush=True)
    try:
        summary = run(args, output)
    except (Exception, KeyboardInterrupt) as exc:
        summary = {"complete": False, "protocol_version": PROTOCOL, "valid": False,
                   "functional_success": False, "error": f"{type(exc).__name__}: {exc}", "evidence_dir": str(output)}
    write_json(output / "summary.json", summary)
    print(json.dumps(summary, indent=2, allow_nan=False), flush=True)
    return 0 if summary["valid"] and summary["functional_success"] else 1


if __name__ == "__main__":
    sys.exit(main())
