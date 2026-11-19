"""Prepare, record a baseline, and run one fixed-replica experiment.

The existing benchmark and baseline scripts remain separate child processes.
Their evidence directories are linked in an execution manifest, including on
failure. This controller does not select results or update the run registry.
"""

import argparse
import hashlib
import json
from pathlib import Path
import signal
import subprocess
import sys
import time
from datetime import datetime, timezone

ROOT = Path(__file__).resolve().parents[1]
KUBE = ["kubectl", "--context", "kind-sen421", "-n", "sen421"]
SELECTOR = "app.kubernetes.io/name=sentiment-api"
FROZEN_FILES = ["requirements.load.txt", "load/locustfile.py",
                "load/workload.json", "scripts/run_load_pilot.py"]


def now():
    return datetime.now(timezone.utc).isoformat()


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def relative(path):
    return str(path.resolve().relative_to(ROOT))


def digest(path):
    return hashlib.sha256(path.read_bytes()).hexdigest()


def identities(pods, count):
    if len(pods["items"]) != count:
        raise RuntimeError("Live API pod count differs from the baseline")
    result = {}
    for pod in pods["items"]:
        status = pod.get("status", {})
        if (pod["metadata"].get("deletionTimestamp") or status.get("phase") != "Running"
                or not any(c.get("type") == "Ready" and c.get("status") == "True"
                           for c in status.get("conditions", []))):
            raise RuntimeError("Live API pods are not stably Ready before load")
        container = next(c for c in status["containerStatuses"] if c["name"] == "api")
        if container["restartCount"] != 0:
            raise RuntimeError("API restart count changed before load")
        result[pod["metadata"]["name"]] = {
            "uid": pod["metadata"]["uid"], "container_id": container["containerID"],
            "image_id": container["imageID"]}
    return result


class Recorder:
    def __init__(self, directory, manifest):
        self.directory = directory
        self.manifest = manifest
        self.child = None

    def save(self, **values):
        self.manifest.update(values)
        self.manifest["updated_at_utc"] = now()
        temporary = self.directory / "manifest.json.tmp"
        temporary.write_text(json.dumps(self.manifest, indent=2, allow_nan=False) + "\n")
        temporary.replace(self.directory / "manifest.json")

    def capture(self, arguments, name, timeout=30):
        result = subprocess.run(arguments, cwd=ROOT, capture_output=True,
                                text=True, timeout=timeout)
        (self.directory / f"{name}.stdout.txt").write_text(result.stdout)
        (self.directory / f"{name}.stderr.txt").write_text(result.stderr)
        with (self.directory / "commands.jsonl").open("a") as stream:
            stream.write(json.dumps({"at_utc": now(), "command": arguments,
                                     "returncode": result.returncode, "artifact": name}) + "\n")
        if result.returncode:
            raise RuntimeError(f"{name} failed ({result.returncode}): {result.stderr[-1000:]}")
        return result.stdout

    def stream_child(self, arguments, phase, expected_parent):
        self.save(phase=phase, **{f"{phase}_command": arguments})
        with (self.directory / f"{phase}_console.log").open("w", buffering=1) as log:
            self.child = subprocess.Popen(arguments, cwd=ROOT, stdin=subprocess.DEVNULL,
                                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                          text=True, bufsize=1)
            for line in self.child.stdout:
                log.write(line)
                print(line, end="", flush=True)
                if line.startswith("Results: "):
                    path = Path(line[len("Results: "):].strip()).resolve()
                    if path.parent != expected_parent.resolve():
                        raise RuntimeError(f"Unexpected {phase} evidence directory: {path}")
                    self.save(**{f"{phase}_dir": relative(path)})
            code = self.child.wait()
        self.child = None
        self.save(**{f"{phase}_exit_code": code})
        return code

    def stop_child(self):
        if self.child is not None and self.child.poll() is None:
            self.child.send_signal(signal.SIGINT)
            try:
                self.child.wait(timeout=45)
            except subprocess.TimeoutExpired:
                self.child.kill()
                self.child.wait(timeout=5)


def frozen_reference(registry):
    metadata = read(ROOT / registry["main_runs"]["A1"]["raw_dir"] / "metadata.json")
    expected = {name: metadata["source_hashes"][name] for name in FROZEN_FILES}
    actual = {name: digest(ROOT / name) for name in FROZEN_FILES}
    if actual != expected:
        raise RuntimeError("Load implementation differs from the registered A1 source hashes")
    return metadata, expected


def run(recorder, case, count, reference_metadata):
    r = recorder
    r.save(phase="preparation")
    r.capture(KUBE + ["--request-timeout=15s", "get", "deployment,service,hpa,pods", "-o", "json"],
              "resources_before")
    steps = [
        ("disable_hpa", ["delete", "hpa", "sentiment-api", "--ignore-not-found"], 30),
        ("scale_to_zero", ["scale", "deployment/sentiment-api", "--replicas=0"], 30),
        ("wait_for_deletion", ["wait", "--for=delete", "pod", "-l", SELECTOR, "--timeout=120s"], 140),
        ("scale_to_target", ["scale", "deployment/sentiment-api", f"--replicas={count}"], 30),
        ("rollout", ["rollout", "status", "deployment/sentiment-api", "--timeout=180s"], 200),
    ]
    for name, arguments, timeout in steps:
        print(f"Preparation: {name}", flush=True)
        output = r.capture(KUBE + arguments, name, timeout)
        print(output, end="", flush=True)

    available = False
    for attempt in range(1, 13):
        try:
            pods = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "pods", "-l", SELECTOR,
                                                "-o", "json"], f"metric_pods_{attempt:02d}"))
            names = set(identities(pods, count))
            metrics = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "--raw",
                "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"], f"metrics_{attempt:02d}"))
            have = {item["metadata"]["name"] for item in metrics["items"]
                    if any(c["name"] == "api" and "cpu" in c.get("usage", {})
                           and "memory" in c.get("usage", {}) for c in item.get("containers", []))}
            available = names <= have
        except (RuntimeError, KeyError, ValueError, StopIteration, subprocess.SubprocessError) as exc:
            print(f"Waiting for metrics ({attempt}/12): {exc}", flush=True)
        if available:
            break
        print(f"Waiting for metrics for all {count} API pods ({attempt}/12)...", flush=True)
        time.sleep(5)
    if not available:
        raise RuntimeError("Metrics were not available for every initial API pod")

    r.save(preparation_completed=True)
    code = r.stream_child([sys.executable, str(ROOT / "scripts/check_baseline.py"), "--case", case],
                          "baseline", ROOT / "results/preliminary/baseline")
    if code != 0:
        r.save(phase="baseline_failed")
        return code
    baseline_dir = ROOT / r.manifest["baseline_dir"]
    baseline = read(baseline_dir / "summary.json")
    if not baseline.get("baseline_passed") or baseline.get("case") != case:
        raise RuntimeError("Baseline did not validate the requested configuration")
    r.save(baseline_passed=True, phase="preload_linkage_check",
           baseline_summary_sha256=digest(baseline_dir / "summary.json"))
    reference = read(ROOT / "results/preliminary/experiment_reference.json")
    reference_matches = read(baseline_dir / "reference_used.json") == reference
    r.save(baseline_reference_matches=reference_matches)
    if not reference_matches:
        raise RuntimeError("Baseline used a different experiment reference")
    live = json.loads(r.capture(KUBE + ["--request-timeout=15s", "get", "pods", "-l", SELECTOR,
                                       "-o", "json"], "pods_before_load"))
    same_live = identities(live, count) == baseline["initial_identities"]["api"]
    r.save(preload_identity_match=same_live)
    if not same_live:
        raise RuntimeError("Pod/container identities changed after baseline; load was not launched")
    r.save(phase="baseline_validated")

    code = r.stream_child([sys.executable, str(ROOT / "scripts/run_load_pilot.py"),
                          "--replicas", str(count), "--users", "6", "--seconds", "180",
                          "--sample-seconds", "5", "--host", "http://127.0.0.1:8081"],
                          "load", ROOT / "results/preliminary/load_pilot")
    if not r.manifest.get("load_dir"):
        raise RuntimeError("Load controller did not report an evidence directory")
    load_dir = ROOT / r.manifest["load_dir"]
    summary = read(load_dir / "summary.json")
    keys = ("complete", "valid", "request_measurements_valid", "resource_measurements_valid",
            "functional_success", "measurement_issues", "functional_issues", "requests", "errors",
            "successful_requests_per_s_including_drain", "successful_request_latency_ms", "error")
    r.save(load_result={key: summary[key] for key in keys if key in summary},
           load_summary_sha256=digest(load_dir / "summary.json"))
    if not summary.get("complete"):
        r.save(phase="load_incomplete", execution_complete=False)
        return code or 1
    metadata, timing = read(load_dir / "metadata.json"), read(load_dir / "client_timing.json")
    checks = {
        "baseline_finished_before_load": baseline["validated_at_epoch_s"] <= timing["test_started_at_epoch_s"],
        "pod_identities_match": baseline["initial_identities"]["api"] == metadata["expected_pods"],
        "load_source_hashes_match": metadata["source_hashes"] == r.manifest["frozen_load_source_hashes"],
        "workload_matches_A1": metadata["workload"] == reference_metadata["workload"],
        "payload_matches_A1": metadata["request_payload"] == reference_metadata["request_payload"],
        "requested_settings_match": metadata["replicas"] == count and metadata["users"] == 6
            and metadata["requested_run_time_s"] == 180 and metadata["host"] == "http://127.0.0.1:8081",
    }
    r.save(phase="recorded" if all(checks.values()) else "linkage_failed", execution_complete=True,
           linkage_checks=checks, linkage_valid=all(checks.values()))
    return code if all(checks.values()) else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--label", required=True, choices=("A1", "A2", "A3", "B1", "B2", "B3"))
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--reason", default="", help="Document a deliberate additional attempt")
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
    if args.label != pending:
        raise RuntimeError(f"Next unregistered planned slot is {pending}, not {args.label}")
    reference_metadata, frozen = frozen_reference(registry)
    case = args.label[0]
    directory.mkdir(parents=True)
    r = Recorder(directory, {
        "schema_version": 1, "controller_version": "fixed-experiment-1",
        "label": args.label, "case": case, "attempt": args.attempt,
        "attempt_reason": args.reason, "created_at_utc": now(),
        "execution_dir": relative(directory), "registry_sha256": digest(registry_path),
        "phase": "created", "execution_complete": False, "preparation_completed": False,
        "baseline_dir": None, "baseline_passed": False, "load_dir": None,
        "linkage_valid": False, "frozen_load_source_hashes": frozen,
        "controller_sha256": digest(Path(__file__)),
    })
    r.save()
    print(f"Execution record: {directory / 'manifest.json'}", flush=True)
    try:
        r.save(source_commit=r.capture(["git", "rev-parse", "HEAD"], "source_commit").strip())
        code = run(r, case, 3 if case == "B" else 1, reference_metadata)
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
