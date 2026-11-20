"""Link fresh preparation, a C baseline, and one unchanged HPA load cycle.

This controller records evidence. It does not register a preferred result or
modify the benchmark, application, or analysis implementation.
"""

import argparse
from datetime import datetime
import json
import math
from pathlib import Path
import re
import sys
import time

from run_fixed_experiment import (
    ROOT, KUBE, SELECTOR, Recorder, digest, frozen_reference, identities,
    now, read, relative,
)

METRICS = "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"
HPA_FILES = (
    "scripts/run_hpa_pilot.py", "scripts/run_load_pilot.py",
    "load/hpa_locustfile.py", "load/workload.json",
    "requirements.load.txt", "k8s/api-hpa.yaml",
)
REVIEWED_HPA_SOURCES = {
    "scripts/run_hpa_pilot.py": "cadb00b855a85d148a58eb118d7ea9cc1fd724091d0ff81a1231f2265f946129",
    "load/hpa_locustfile.py": "a3ced96735389f4001243efea85167c5ef591a8a1b7bd8ebfe5b26678ab0dfa8",
}


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def epoch(value):
    return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()


def duration(value):
    parts = re.findall(r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|ms|s|m|h)", value)
    require("".join(n + unit for n, unit in parts) == value and bool(parts),
            f"Unsupported metric window: {value}")
    factors = {"ns": 1e-9, "us": 1e-6, "µs": 1e-6, "ms": .001,
               "s": 1, "m": 60, "h": 3600}
    seconds = sum(float(n) * factors[unit] for n, unit in parts)
    require(math.isfinite(seconds) and seconds > 0, "Invalid metric window")
    return seconds


def idle_seed_metric(pods, metrics, observed_epoch):
    """Require one fresh CPU window wholly after this seed became Ready."""
    names = identities(pods, 1)
    pod = pods["items"][0]
    name = next(iter(names))
    ready_at = epoch(next(c["lastTransitionTime"] for c in pod["status"]["conditions"]
                          if c["type"] == "Ready" and c["status"] == "True"))
    container = next(c for c in pod["status"]["containerStatuses"] if c["name"] == "api")
    started_at = epoch(container["state"]["running"]["startedAt"])
    row = next((item for item in metrics.get("items", [])
                if item["metadata"]["name"] == name), None)
    if row is None or not row.get("timestamp") or not row.get("window"):
        return False
    usage = next((c.get("usage", {}) for c in row.get("containers", [])
                  if c["name"] == "api"), {})
    if "cpu" not in usage or "memory" not in usage:
        return False
    value = usage["cpu"]
    suffix = value[-1:]
    if suffix in ("n", "u", "m"):
        cores = float(value[:-1]) * {"n": 1e-9, "u": 1e-6, "m": .001}[suffix]
    else:
        cores = float(value)
    stamp = epoch(row["timestamp"])
    return (math.isfinite(cores) and 0 <= cores < .6
            and 0 <= observed_epoch - stamp <= 45
            and stamp - duration(row["window"]) >= max(ready_at, started_at))


def check_hpa(resource):
    require(resource.get("kind") == "HorizontalPodAutoscaler"
            and resource["metadata"]["name"] == "sentiment-api"
            and resource["metadata"].get("namespace") == "sen421", "Unexpected HPA object")
    spec = resource["spec"]
    require(spec["scaleTargetRef"] == {
        "apiVersion": "apps/v1", "kind": "Deployment", "name": "sentiment-api"
    } and spec.get("minReplicas") == 1 and spec.get("maxReplicas") == 3,
        "HPA target or 1-3 bounds differ from the protocol")
    require(spec.get("metrics") == [{"type": "Resource", "resource": {
        "name": "cpu", "target": {"type": "Utilization", "averageUtilization": 60}
    }}], "Expected the reviewed 60% CPU metric")
    for direction, window, count, period in (
        ("scaleUp", 0, 2, 15), ("scaleDown", 60, 1, 30)
    ):
        behavior = spec.get("behavior", {}).get(direction, {})
        require(behavior.get("stabilizationWindowSeconds") == window
                and behavior.get("selectPolicy") == "Max"
                and behavior.get("policies") == [{
                    "type": "Pods", "value": count, "periodSeconds": period
                }], f"Unexpected {direction} policy")
    return spec


def get_pods(r, artifact):
    return json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "pods", "-l",
                                       SELECTOR, "-o", "json"], artifact))


def hpa_idle(hpa, pods, seed_identity):
    spec = check_hpa(hpa)
    status = hpa.get("status", {})
    conditions = {c["type"]: c["status"] for c in status.get("conditions", [])}
    utilization = [m.get("resource", {}).get("current", {}).get("averageUtilization")
                   for m in status.get("currentMetrics", [])
                   if m.get("type") == "Resource" and m.get("resource", {}).get("name") == "cpu"]
    if len(pods["items"]) != 1:
        return False
    require(identities(pods, 1) == seed_identity, "Seed identity changed during preparation")
    return (spec["minReplicas"] == status.get("currentReplicas") == status.get("desiredReplicas") == 1
            and conditions.get("AbleToScale") == conditions.get("ScalingActive") == "True"
            and len(utilization) == 1 and utilization[0] is not None
            and 0 <= utilization[0] < 60)


def prepare(r):
    r.save(phase="preparation")
    planned = json.loads(r.capture(KUBE + ["apply", "--dry-run=server", "-f",
        "k8s/api-hpa.yaml", "-o", "json"], "hpa_server_dry_run"))
    check_hpa(planned)
    before = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get",
        "deployment,service,hpa,pods", "-o", "json"], "resources_before"))
    require(not any(item.get("kind") == "HorizontalPodAutoscaler"
                    and item["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
                    and item["metadata"]["name"] != "sentiment-api"
                    for item in before.get("items", [])), "Another HPA controls the API")
    for name, arguments, timeout in (
        ("disable_hpa", ["delete", "hpa", "sentiment-api", "--ignore-not-found"], 30),
        ("scale_to_zero", ["scale", "deployment/sentiment-api", "--replicas=0"], 30),
        ("wait_for_deletion", ["wait", "--for=delete", "pod", "-l", SELECTOR, "--timeout=120s"], 140),
        ("scale_to_one", ["scale", "deployment/sentiment-api", "--replicas=1"], 30),
        ("rollout", ["rollout", "status", "deployment/sentiment-api", "--timeout=180s"], 200),
    ):
        print(f"Preparation: {name}", flush=True)
        print(r.capture(KUBE + arguments, name, timeout), end="", flush=True)
    seed_identity = None
    for attempt in range(1, 25):
        pods = get_pods(r, f"seed_pods_{attempt:02d}")
        metrics = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "--raw", METRICS],
                                       f"seed_metrics_{attempt:02d}"))
        if idle_seed_metric(pods, metrics, time.time()):
            seed_identity = identities(pods, 1)
            break
        print(f"Waiting for a fresh post-startup idle CPU window ({attempt}/24)...", flush=True)
        if attempt < 24:
            time.sleep(5)
    require(seed_identity is not None, "Seed idle CPU metric did not become available")
    applied = json.loads(r.capture(KUBE + ["apply", "-f", "k8s/api-hpa.yaml", "-o", "json"],
                                   "create_fresh_hpa"))
    spec = check_hpa(applied)
    for attempt in range(1, 25):
        hpa = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "hpa/sentiment-api",
                                          "-o", "json"], f"idle_hpa_{attempt:02d}"))
        require(hpa["metadata"]["uid"] == applied["metadata"]["uid"] and hpa["spec"] == spec,
                "Fresh HPA identity/specification changed before baseline")
        if hpa_idle(hpa, get_pods(r, f"idle_pods_{attempt:02d}"), seed_identity):
            r.save(preparation_completed=True, seed_identity=seed_identity,
                   initial_hpa_uid=hpa["metadata"]["uid"], initial_hpa_spec=spec)
            return
        print(f"Waiting for HPA current=desired=1 with valid idle metrics ({attempt}/24)...", flush=True)
        if attempt < 24:
            time.sleep(5)
    raise RuntimeError("Fresh HPA did not reach the required idle state")


def run(r, reference):
    prepare(r)
    code = r.stream_child([sys.executable, str(ROOT / "scripts/check_baseline.py"), "--case", "C"],
                          "baseline", ROOT / "results/preliminary/baseline")
    if code:
        r.save(phase="baseline_failed")
        return code
    base_dir = ROOT / r.manifest["baseline_dir"]
    baseline = read(base_dir / "summary.json")
    require(baseline.get("case") == "C" and baseline.get("baseline_passed"), "C baseline did not pass")
    hpa = baseline["initial_identities"]["hpa"]
    matches = read(base_dir / "reference_used.json") == read(ROOT / "results/preliminary/experiment_reference.json")
    r.save(baseline_passed=True, baseline_summary_sha256=digest(base_dir / "summary.json"),
           baseline_reference_matches=matches)
    require(matches, "Baseline reference differs from the experiment reference")
    require(hpa["metadata"]["uid"] == r.manifest["initial_hpa_uid"]
            and hpa["spec"] == r.manifest["initial_hpa_spec"], "Baseline used another HPA")
    live = get_pods(r, "pods_before_load")
    same = identities(live, 1) == baseline["initial_identities"]["api"] == r.manifest["seed_identity"]
    r.save(preload_identity_match=same)
    require(same, "Pod/container identity changed after baseline; load was not launched")
    live_hpa = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "hpa/sentiment-api",
                                          "-o", "json"], "hpa_before_load"))
    require(live_hpa["metadata"]["uid"] == hpa["metadata"]["uid"] and live_hpa["spec"] == hpa["spec"]
            and hpa_idle(live_hpa, live, r.manifest["seed_identity"]), "HPA changed after baseline")
    code = r.stream_child([sys.executable, str(ROOT / "scripts/run_hpa_pilot.py"),
        "--users", "6", "--load-seconds", "180", "--baseline-seconds", "30",
        "--cooldown-timeout", "180", "--idle-hold-seconds", "20", "--sample-seconds", "5",
        "--host", "http://127.0.0.1:8081"], "load", ROOT / "results/preliminary/hpa_pilot")
    require(bool(r.manifest.get("load_dir")), "HPA runner did not report an evidence directory")
    out = ROOT / r.manifest["load_dir"]
    summary = read(out / "summary.json")
    r.save(load_result=summary, load_summary_sha256=digest(out / "summary.json"))
    if not summary.get("complete"):
        r.save(phase="load_incomplete")
        return code or 1
    metadata, timing = read(out / "metadata.json"), read(out / "client_timing.json")
    initial_pods, initial_hpa = read(out / "pods_before.json"), read(out / "hpas_before.json")
    targets = [item for item in initial_hpa["items"]
               if item["spec"]["scaleTargetRef"].get("name") == "sentiment-api"]
    after_hashes = {name: digest(ROOT / name) for name in HPA_FILES}
    workload = metadata["workload"]
    checks = {
        "baseline_finished_before_load": baseline["validated_at_epoch_s"] <= timing["test_started_at_epoch_s"],
        "pod_identities_match": identities(initial_pods, 1) == baseline["initial_identities"]["api"],
        "hpa_identity_and_spec_match": len(targets) == 1
            and targets[0]["metadata"]["uid"] == hpa["metadata"]["uid"]
            and targets[0]["spec"] == hpa["spec"] == metadata["hpa_spec"],
        "load_source_hashes_match": metadata["source_hashes"] == r.manifest["frozen_hpa_source_hashes"],
        "load_source_unchanged_after_run": after_hashes == r.manifest["frozen_hpa_source_hashes"],
        "workload_matches_A1": workload == reference["workload"],
        "derived_payload_matches_A1": {"text": workload["text_unit"] * workload["repetitions"]}
            == reference["request_payload"],
        "requested_settings_match": metadata["users"] == 6 and metadata["load_seconds"] == 180
            and metadata["baseline_seconds"] == 30 and metadata["cooldown_timeout_s"] == 180
            and metadata["idle_hold_seconds"] == 20 and metadata["sample_seconds"] == 5
            and metadata["host"] == "http://127.0.0.1:8081",
    }
    r.save(phase="recorded" if all(checks.values()) else "linkage_failed", execution_complete=True,
           linkage_checks=checks, linkage_valid=all(checks.values()), source_hashes_after=after_hashes)
    return code if all(checks.values()) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True, choices=("C1", "C2", "C3"))
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    if args.attempt < 1 or args.attempt > 1 and not args.reason.strip():
        parser.error("Use a positive attempt number and provide --reason for an additional attempt")
    directory = ROOT / "results/experiments/load_comparison" / f"{args.label}-attempt-{args.attempt}"
    if directory.exists():
        print("Existing execution record; no preparation or load was repeated.")
        print(json.dumps(read(directory / "manifest.json"), indent=2))
        return 0
    registry_path = ROOT / "results/analysis/load_comparison/run_registry.json"
    registry = read(registry_path)
    pending = next((label for label in registry["planned_order"] if label not in registry["main_runs"]), None)
    require(args.label == pending, f"Next unregistered planned slot is {pending}, not {args.label}")
    reference, common_hashes = frozen_reference(registry)
    require(all(digest(ROOT / name) == value for name, value in REVIEWED_HPA_SOURCES.items()),
            "HPA benchmark source differs from the reviewed version")
    frozen = {name: digest(ROOT / name) for name in HPA_FILES}
    if args.label != "C1":
        first = read(ROOT / registry["main_runs"]["C1"]["raw_dir"] / "metadata.json")
        require(frozen == first["source_hashes"], "HPA implementation differs from registered C1")
    directory.mkdir(parents=True)
    r = Recorder(directory, {
        "schema_version": 1, "controller_version": "hpa-experiment-1",
        "label": args.label, "case": "C", "attempt": args.attempt, "attempt_reason": args.reason,
        "created_at_utc": now(), "execution_dir": relative(directory),
        "registry_sha256": digest(registry_path), "controller_sha256": digest(Path(__file__)),
        "recorder_sha256": digest(ROOT / "scripts/run_fixed_experiment.py"),
        "frozen_common_source_hashes": common_hashes, "frozen_hpa_source_hashes": frozen,
        "phase": "created", "execution_complete": False, "preparation_completed": False,
        "baseline_dir": None, "baseline_passed": False, "load_dir": None, "linkage_valid": False,
    })
    r.save()
    print(f"Execution record: {directory / 'manifest.json'}", flush=True)
    try:
        r.save(source_commit=r.capture(["git", "rev-parse", "HEAD"], "source_commit").strip())
        code = run(r, reference)
    except (Exception, KeyboardInterrupt) as exc:
        r.stop_child()
        r.save(phase="interrupted" if isinstance(exc, KeyboardInterrupt) else "failed",
               error=f"{type(exc).__name__}: {exc}")
        code = 130 if isinstance(exc, KeyboardInterrupt) else 1
    print("Execution manifest:", flush=True)
    print(json.dumps(r.manifest, indent=2, allow_nan=False), flush=True)
    return code


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        print(f"Experiment was not started: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
