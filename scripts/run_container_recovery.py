"""Measure one controlled API-container stop with paced HTTP probes."""

import argparse
import http.client
import json
import math
from pathlib import Path
import statistics
import subprocess
import sys
import threading
import time

from run_fixed_experiment import (
    Recorder, ROOT, SELECTOR, digest, frozen_reference, identities, read,
)

VERSION = "container-recovery-2"
KUBE = ["kubectl", "--context", "kind-sen421", "--request-timeout=10s",
        "-n", "sen421"]
NODE = "sen421-control-plane"
SECONDS = 180
FAULT_AT = 60
PERIOD = 1
HTTP_TIMEOUT = 2
HOLD = 10
MAX_POLL_GAP = 5
ORDER = ["R1-1", "R3-1", "R3-2", "R1-2", "R1-3", "R3-3"]
STUDY = ROOT / "results/experiments/container_recovery"
SOURCES = [
    "scripts/run_container_recovery.py", "scripts/run_fixed_experiment.py",
    "scripts/check_baseline.py", "scripts/run_load_pilot.py",
    "scripts/run_hpa_pilot.py", "app/main.py", "load/workload.json",
    "load/locustfile.py", "requirements.load.txt",
    "k8s/nginx/default.conf", "docs/container_recovery.md",
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def atomic_json(path, value):
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps(value, indent=2, allow_nan=False) + "\n", encoding="utf-8"
    )
    temporary.replace(path)


def status(pod):
    return next((c for c in pod.get("status", {}).get("containerStatuses", [])
                 if c["name"] == "api"), {})


def pod_ready(pod):
    return (not pod["metadata"].get("deletionTimestamp")
            and pod.get("status", {}).get("phase") == "Running"
            and any(c["type"] == "Ready" and c["status"] == "True"
                    for c in pod.get("status", {}).get("conditions", [])))


def nginx_identity(pods):
    matches = [p for p in pods["items"]
               if p["metadata"].get("labels", {}).get("app") == "nginx-proxy"]
    require(len(matches) == 1 and pod_ready(matches[0]), "Nginx is not Ready")
    pod = matches[0]
    container = next(c for c in pod["status"]["containerStatuses"]
                     if c["name"] == "nginx-unprivileged")
    require(container["ready"], "Nginx container is not ready")
    return {"uid": pod["metadata"]["uid"],
            "container_id": container["containerID"],
            "image_id": container["imageID"]}


def api_pods(pods):
    return {"items": [p for p in pods["items"]
                      if p["metadata"].get("labels", {}).get(
                          "app.kubernetes.io/name") == "sentiment-api"]}


def check_controls(data, original, count):
    deployments = [x for x in data["items"] if x["kind"] == "Deployment"
                   and x["metadata"]["name"] == "sentiment-api"]
    require(len(deployments) == 1, "API Deployment is missing")
    current = deployments[0]
    require(current["metadata"]["uid"] == original["metadata"]["uid"]
            and current["spec"]["template"] == original["spec"]["template"]
            and current["spec"]["replicas"] == count,
            "Deployment identity, template, or desired replicas changed")
    require(not any(x["kind"] == "HorizontalPodAutoscaler"
                    and x["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
                    for x in data["items"]), "HPA targets the API during recovery")


def probe(host, port, workload, expected_names):
    started, epoch = time.perf_counter(), time.time()
    row = {"started_at_perf_counter_s": started, "started_at_epoch_s": epoch,
           "status_code": None, "pod_name": None, "success": False, "error": None}
    connection = http.client.HTTPConnection(host, port, timeout=HTTP_TIMEOUT)
    try:
        body = json.dumps({"text": workload["text_unit"] * workload["repetitions"]})
        connection.request("POST", "/predict", body=body.encode(), headers={
            "Content-Type": "application/json", "Accept": "application/json",
            "Connection": "close",
        })
        response = connection.getresponse()
        row["status_code"] = response.status
        row["pod_name"] = response.getheader("X-Pod-Name")
        content = response.read()
        require(response.status == 200, f"HTTP {response.status}")
        require(row["pod_name"] in expected_names, "Unexpected/missing X-Pod-Name")
        prediction = json.loads(content)
        require(isinstance(prediction, dict), "Prediction is not a JSON object")
        for key, expected in (
            ("label", workload["expected_label"]),
            ("app_version", workload["app_version"]),
            ("model_revision", workload["model_revision"]),
        ):
            require(prediction.get(key) == expected, f"Unexpected {key}")
        score = prediction.get("score")
        require(type(score) in (int, float) and math.isfinite(score)
                and 0 <= score <= 1, "Invalid prediction score")
        row.update(success=True, validated_response=prediction)
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()
        row["finished_at_perf_counter_s"] = time.perf_counter()
        row["finished_at_epoch_s"] = time.time()
        row["response_time_ms"] = (
            row["finished_at_perf_counter_s"] - started) * 1000
    return row


def latency(rows):
    values = sorted(row["response_time_ms"] for row in rows if row["success"])
    result = {"n": len(values)}
    if values:
        index = (len(values) - 1) * .95
        lower = int(index)
        result.update(mean=statistics.mean(values), median=statistics.median(values),
                      p95_linear=values[lower] + (values[min(lower + 1, len(values)-1)]
                                                 - values[lower]) * (index-lower))
    return result


def request_summary(rows):
    errors = sum(not row["success"] for row in rows)
    return {"requests": len(rows), "errors": errors,
            "failure_fraction": errors / len(rows) if rows else None,
            "successful_latency_ms": latency(rows)}


def non_target_events(frames, initial, target, deadline, fault_start=None):
    """Observed secondary failures; missing observations are not invented states."""
    events = {}
    for frame in frames:
        stamp = frame["finished_perf_counter_s"]
        if stamp > deadline or "pods" not in frame:
            continue
        by_name = {p["metadata"]["name"]: p for p in api_pods(frame["pods"])["items"]}
        for name, expected in initial["api"].items():
            if name == target:
                continue
            pod = by_name.get(name)
            current = status(pod) if pod else {}
            observed = {
                "uid": pod["metadata"]["uid"] if pod else None,
                "container_id": current.get("containerID"),
                "image_id": current.get("imageID"),
                "restart_count": current.get("restartCount"),
                "ready": bool(pod and pod_ready(pod) and current.get("ready")),
                "running": current.get("state", {}).get("running") is not None,
            }
            reasons = []
            if pod is None:
                reasons.append("pod_missing")
            else:
                for field in ("uid", "container_id", "image_id"):
                    if observed[field] != expected[field]:
                        reasons.append(field + ("_changed" if observed[field] else "_unavailable"))
                if observed["restart_count"] != 0:
                    reasons.append("restart_count_changed_or_unavailable")
                if not observed["ready"]:
                    reasons.append("readiness_lost")
                if not observed["running"]:
                    reasons.append("container_not_running")
            if not reasons:
                continue
            key = (name, json.dumps(observed, sort_keys=True), tuple(reasons))
            if key not in events:
                events[key] = {
                    "pod_name": name, "expected_identity": expected,
                    "expected_restart_count": 0, "observed": observed,
                    "reasons": reasons, "observations": 0,
                    "first_observed_perf_counter_s": stamp,
                    "last_observed_perf_counter_s": stamp,
                    "first_seen_after_stop": (
                        stamp >= fault_start if fault_start is not None else None),
                }
            events[key]["observations"] += 1
            events[key]["last_observed_perf_counter_s"] = stamp
    return list(events.values())


def accepted_records():
    """The earliest eligible attempt fills each slot, including service failures."""
    records = {}
    for label in ORDER:
        candidates = []
        for path in STUDY.glob(f"{label}-attempt-*/manifest.json"):
            record = read(path)
            require(record.get("mode") in ("main", "pilot"),
                    f"Legacy/unclassified record requires review: {path}")
            if record["mode"] != "main":
                continue
            if (record.get("execution_complete") and record.get("comparison_eligible")
                    and record.get("included_in_main_comparison")):
                candidates.append((record["attempt"], path, record))
        if candidates:
            _, path, record = min(candidates, key=lambda value: value[0])
            records[label] = (path, record)
    return records


def recovery(frames, fault_start, deadline, target, original, hold=HOLD):
    first = None
    candidate = None
    candidate_id = None
    previous = None
    confirmed = None
    target_restarts = 0
    target_replaced = False
    for frame in frames:
        stamp = frame["finished_perf_counter_s"]
        if stamp < fault_start or stamp > deadline:
            continue
        pods = frame.get("pods", {}).get("items", [])
        pod = next((p for p in pods if p["metadata"]["name"] == target), None)
        container = status(pod) if pod else {}
        if pod and pod["metadata"]["uid"] != original["uid"]:
            target_replaced = True
        target_restarts = max(target_restarts, container.get("restartCount", 0))
        good = (
            pod is not None and pod["metadata"]["uid"] == original["uid"]
            and pod_ready(pod) and container.get("ready")
            and container.get("state", {}).get("running") is not None
            and container.get("containerID")
            and container["containerID"] != original["container_id"]
            and container.get("imageID") == original["image_id"]
            and container.get("restartCount", 0) >= 1
        )
        if not good:
            candidate = candidate_id = previous = None
            continue
        if first is None:
            first = stamp
        current_id = container["containerID"]
        if (candidate is None or current_id != candidate_id
                or previous is None or stamp - previous > MAX_POLL_GAP):
            candidate, candidate_id = stamp, current_id
        previous = stamp
        if stamp - candidate >= hold:
            confirmed = stamp
            break
    stable = candidate if confirmed is not None else None
    return {
        "target_container_recovered": stable is not None,
        "first_observed_new_container_ready_after_stop_s":
            first - fault_start if first is not None else None,
        "recovery_time_s": stable - fault_start if stable is not None else None,
        "stable_recovery_confirmed_after_stop_s":
            confirmed - fault_start if confirmed is not None else None,
        "required_ready_hold_s": hold,
        "recovered_container_id": candidate_id if stable is not None else None,
        "target_restart_count_at_recovery_or_last_sample": target_restarts,
        "target_pod_replaced": target_replaced,
        "stable_ready_streak_started_perf_counter_s": stable,
    }


def observe(recorder, count, initial, deployment, workload, *,
            seconds=SECONDS, fault_at=FAULT_AT, period=PERIOD, hold=HOLD,
            host="127.0.0.1", port=8081):
    r = recorder
    directory = r.directory
    target = sorted(initial["api"])[0]
    old = initial["api"][target]
    stop_event = threading.Event()
    rows, frames, control_issues = [], [], []
    probe_state = {"attempts_started": 0, "attempts_recorded": 0, "skipped_slots": 0}
    fault = {"attempted": False, "complete": False, "target_pod": target,
             "original_identity": old, "planned_offset_s": fault_at}
    started, epoch = time.perf_counter(), time.time()
    deadline = started + seconds
    r.save(phase="observation", observation_started_at_perf_counter_s=started,
           observation_started_at_epoch_s=epoch, target_pod=target,
           expected_initial_identities=initial)

    def probe_worker():
        scheduled = started
        try:
            with (directory / "probe_requests.jsonl").open("x", buffering=1) as stream:
                while scheduled < deadline and not stop_event.is_set():
                    if stop_event.wait(max(0, scheduled - time.perf_counter())):
                        break
                    if time.perf_counter() >= deadline:
                        break
                    probe_state["attempts_started"] += 1
                    row = probe(host, port, workload, set(initial["api"]))
                    row.update(attempt_id=probe_state["attempts_started"],
                               scheduled_offset_s=scheduled-started)
                    rows.append(row)
                    stream.write(json.dumps(row, allow_nan=False) + "\n")
                    probe_state["attempts_recorded"] += 1
                    scheduled += period
                    while scheduled < time.perf_counter() and scheduled < deadline:
                        probe_state["skipped_slots"] += 1
                        scheduled += period
        except Exception as exc:
            probe_state["worker_error"] = f"{type(exc).__name__}: {exc}"

    def fault_worker():
        try:
            if stop_event.wait(max(0, started + fault_at - time.perf_counter())):
                return
            live = json.loads(r.capture(
                KUBE + ["get", "pods", "-l", SELECTOR, "-o", "json"],
                "fault_pods_before", 15))
            require(identities(live, count) == initial["api"],
                    "API identities/readiness changed before the stop")
            for frame in list(frames):
                require(not frame.get("issue")
                        and identities(api_pods(frame["pods"]), count) == initial["api"],
                        "An API identity/readiness observation changed before injection")
            completed = list(rows)
            require(completed and all(row["success"] for row in completed),
                    "A probe failed before injection; stop was not requested")
            container_id = old["container_id"].removeprefix("containerd://")
            require(container_id != old["container_id"] and container_id
                    and all(c in "0123456789abcdef" for c in container_id),
                    "Expected an exact containerd container ID")
            runtime = json.loads(r.capture(
                ["docker", "exec", NODE, "crictl", "inspect", container_id],
                "fault_runtime_before", 15))
            require(runtime["status"]["id"] == container_id
                    and runtime["status"]["state"] == "CONTAINER_RUNNING",
                    "The selected container is not running in the runtime")
            if stop_event.is_set():
                return
            fault.update(
                attempted=True, started_at_perf_counter_s=time.perf_counter(),
                started_at_epoch_s=time.time(),
                command=["docker", "exec", NODE, "crictl", "stop",
                         "--timeout", "1", container_id])
            atomic_json(directory / "fault.json", fault)
            print(f"Stopping only the api container in {target}...", flush=True)
            r.capture(fault["command"], "fault_stop", 25)
            fault.update(complete=True, finished_at_perf_counter_s=time.perf_counter(),
                         finished_at_epoch_s=time.time())
            print("Stop command completed; Kubernetes recovery is being observed.",
                  flush=True)
        except Exception as exc:
            fault["error"] = f"{type(exc).__name__}: {exc}"
            print("Fault injection issue:", fault["error"], flush=True)
        finally:
            atomic_json(directory / "fault.json", fault)

    probe_thread = threading.Thread(target=probe_worker, daemon=True)
    fault_thread = threading.Thread(target=fault_worker, daemon=True)
    probe_thread.start()
    fault_thread.start()
    completed_window = False
    interrupted = None
    next_control, next_print = started, started
    control_number = 0
    try:
        with (directory / "pod_observations.jsonl").open("x", buffering=1) as stream:
            while time.perf_counter() < deadline:
                cycle = time.perf_counter()
                frame = {"started_perf_counter_s": cycle}
                try:
                    response = subprocess.run(
                        KUBE + ["get", "pods", "-o", "json"],
                        capture_output=True, text=True, timeout=15)
                    frame.update(returncode=response.returncode, stderr=response.stderr)
                    require(response.returncode == 0, "Pod observation failed")
                    frame["pods"] = json.loads(response.stdout)
                    require(nginx_identity(frame["pods"]) == initial["nginx"],
                            "Nginx identity/readiness changed during observation")
                    live_names = {p["metadata"]["name"]
                                  for p in api_pods(frame["pods"])["items"]}
                    require(live_names == set(initial["api"]),
                            "The fixed set of API Pod names changed")
                    require(all(
                        p["metadata"]["uid"]
                        == initial["api"][p["metadata"]["name"]]["uid"]
                        for p in api_pods(frame["pods"])["items"]),
                        "An API Pod UID changed")
                except Exception as exc:
                    frame["issue"] = f"{type(exc).__name__}: {exc}"
                frame.update(finished_perf_counter_s=time.perf_counter(),
                             collected_at_epoch_s=time.time())
                frames.append(frame)
                stream.write(json.dumps(frame, allow_nan=False) + "\n")
                if time.perf_counter() >= next_control:
                    try:
                        controls = json.loads(r.capture(
                            KUBE + ["get", "deployment,hpa", "-o", "json"],
                            f"controls_{control_number:03d}", 15))
                        check_controls(controls, deployment, count)
                    except Exception as exc:
                        control_issues.append(f"{type(exc).__name__}: {exc}")
                    control_number += 1
                    next_control = time.perf_counter() + 5
                if time.perf_counter() >= next_print:
                    ready_count = sum(pod_ready(p) for p in
                                      api_pods(frame.get("pods", {"items": []}))["items"])
                    print(f"Observation {time.perf_counter()-started:.1f}s: "
                          f"Ready={ready_count}/{count}, probes={len(rows)}",
                          flush=True)
                    next_print = time.perf_counter() + 15
                stop_event.wait(min(max(0, deadline-time.perf_counter()),
                                    max(0, period-(time.perf_counter()-cycle))))
        completed_window = True
    except (Exception, KeyboardInterrupt) as exc:
        interrupted = f"{type(exc).__name__}: {exc}"
    finally:
        stop_event.set()
        probe_thread.join(timeout=HTTP_TIMEOUT+5)
        fault_thread.join(timeout=45)

    eligible_frames = [f for f in frames if f["finished_perf_counter_s"] <= deadline]
    gaps = [b["finished_perf_counter_s"]-a["finished_perf_counter_s"]
            for a, b in zip(eligible_frames, eligible_frames[1:])]
    gaps += ([eligible_frames[0]["finished_perf_counter_s"]-started,
              deadline-eligible_frames[-1]["finished_perf_counter_s"]]
             if eligible_frames else [seconds])
    monitor_issues = [f["issue"] for f in eligible_frames if f.get("issue")]
    request_issues = []
    if (not completed_window or probe_thread.is_alive() or probe_state.get("worker_error")
            or probe_state["attempts_started"] != probe_state["attempts_recorded"]
            or probe_state["attempts_recorded"] != len(rows) or not rows):
        request_issues.append("The full probe window/accounting did not complete")
    if not fault.get("complete") or fault_thread.is_alive():
        monitor_issues.append("A successful stop of the selected container was not confirmed")
    fault_start = fault.get("started_at_perf_counter_s")
    if fault_start is not None and not 0 <= fault_start-started-fault_at <= 5:
        monitor_issues.append("Actual stop offset differed from the planned offset by over 5s")
    if max(gaps) > MAX_POLL_GAP:
        monitor_issues.append("A Pod observation gap exceeded 5s")
    monitor_issues.extend(control_issues)
    result = {
        "protocol_version": VERSION, "execution_complete": completed_window,
        "request_measurements_valid": not request_issues,
        "recovery_measurements_valid": not monitor_issues and completed_window,
        "request_measurement_issues": request_issues,
        "recovery_measurement_issues": sorted(set(monitor_issues)),
        "interruption": interrupted,
        "observation_duration_s": seconds,
        "largest_pod_observation_gap_s": max(gaps),
        "probe_accounting": probe_state,
        "last_probe_finished_offset_s": max(
            (row["finished_at_perf_counter_s"]-started for row in rows), default=None),
        "probe_drain_s": max(
            (max(0, row["finished_at_perf_counter_s"]-deadline) for row in rows),
            default=0),
        "all_probes": request_summary(rows),
        "fault": fault,
        "clock_max_wall_minus_monotonic_abs_s": max(
            (abs((f["collected_at_epoch_s"]-epoch)
                 -(f["finished_perf_counter_s"]-started)) for f in frames),
            default=None),
        "clock_interpretation": "Primary intervals use the same process's monotonic clock.",
    }
    if fault_start is not None:
        result.update(recovery(
            eligible_frames, fault_start, deadline, target, old, hold))
        phases = {"before_stop": [], "straddling_stop": [], "after_stop": []}
        for row in rows:
            phase = ("before_stop" if row["finished_at_perf_counter_s"] <= fault_start
                     else "after_stop" if row["started_at_perf_counter_s"] >= fault_start
                     else "straddling_stop")
            phases[phase].append(row)
        result["probe_phases"] = {k: request_summary(v) for k, v in phases.items()}
        successful = [row for row in phases["after_stop"] if row["success"]]
        result["first_success_any_backend_after_stop_command_s"] = (
            successful[0]["finished_at_perf_counter_s"]-fault_start
            if successful else None)
        stable = result["stable_ready_streak_started_perf_counter_s"]
        target_success = [row for row in rows if row["success"]
                          and row["pod_name"] == target and stable is not None
                          and row["started_at_perf_counter_s"] >= stable]
        result["first_success_target_after_stable_ready_s"] = (
            target_success[0]["finished_at_perf_counter_s"]-fault_start
            if target_success else None)
        result["recovery_observation_window_s"] = deadline-fault_start
        result["recovery_time_right_censored"] = not result["target_container_recovered"]
    result["comparison_eligible"] = (
        result["request_measurements_valid"] and result["recovery_measurements_valid"])
    result["non_target_container_events"] = non_target_events(
        eligible_frames, initial, target, deadline, fault_start)
    result["non_target_containers_unchanged_in_observations"] = (
        not result["non_target_container_events"])
    result["isolated_stop_comparison_eligible"] = (
        result["comparison_eligible"]
        and result["non_target_containers_unchanged_in_observations"])
    return result


def prepare(r, count):
    resources = json.loads(r.capture(
        KUBE + ["get", "deployment,service,hpa,pods", "-o", "json"],
        "resources_before"))
    require(not any(
        x["kind"] == "HorizontalPodAutoscaler"
        and x["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
        and x["metadata"]["name"] != "sentiment-api"
        for x in resources["items"]), "An unexpected HPA targets the API")
    steps = [
        ("disable_hpa", ["delete", "hpa", "sentiment-api", "--ignore-not-found"], 30),
        ("scale_to_zero", ["scale", "deployment/sentiment-api", "--replicas=0"], 30),
        ("wait_for_deletion", ["wait", "--for=delete", "pod", "-l", SELECTOR,
                               "--timeout=120s"], 140),
        ("scale_to_target", ["scale", "deployment/sentiment-api",
                             f"--replicas={count}"], 30),
        ("rollout", ["rollout", "status", "deployment/sentiment-api",
                     "--timeout=180s"], 200),
    ]
    for name, arguments, timeout in steps:
        print("Preparation:", name, flush=True)
        print(r.capture(KUBE + arguments, name, timeout), end="", flush=True)
    for attempt in range(12):
        try:
            pods = json.loads(r.capture(KUBE + [
                "get", "pods", "-l", SELECTOR, "-o", "json"],
                f"metric_pods_{attempt:02d}"))
            names = set(identities(pods, count))
            metrics = json.loads(r.capture(KUBE + [
                "get", "--raw", "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"],
                f"metrics_{attempt:02d}"))
            if names <= {p["metadata"]["name"] for p in metrics["items"]}:
                break
        except (RuntimeError, KeyError, ValueError, StopIteration):
            pass
        print(f"Waiting for API metrics ({attempt+1}/12)...", flush=True)
        time.sleep(5)
    else:
        raise RuntimeError("Metrics were unavailable before baseline")
    case = "A" if count == 1 else "B"
    code = r.stream_child(
        [sys.executable, str(ROOT / "scripts/check_baseline.py"), "--case", case],
        "baseline", ROOT / "results/preliminary/baseline")
    require(code == 0 and r.manifest.get("baseline_dir"), "Baseline did not pass")
    baseline = ROOT / r.manifest["baseline_dir"]
    summary = read(baseline / "summary.json")
    require(summary["baseline_passed"] and summary["case"] == case,
            "Baseline case/result mismatch")
    require(read(baseline / "reference_used.json") == read(
        ROOT / "results/preliminary/experiment_reference.json"),
        "Baseline reference changed")
    all_pods = json.loads(r.capture(KUBE + ["get", "pods", "-o", "json"],
                                    "pods_before_observation"))
    require(identities(api_pods(all_pods), count)
            == summary["initial_identities"]["api"]
            and nginx_identity(all_pods) == summary["initial_identities"]["nginx"],
            "Identity changed after baseline")
    deployment = json.loads(r.capture(
        KUBE + ["get", "deployment/sentiment-api", "-o", "json"],
        "deployment_before_observation"))
    require(deployment["spec"]["template"]["spec"]["restartPolicy"] == "Always",
            "API restartPolicy is not Always")
    r.save(baseline_passed=True,
           baseline_summary_sha256=digest(baseline / "summary.json"))
    return summary["initial_identities"], deployment


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--replicas", type=int, choices=(1, 3), required=True)
    parser.add_argument("--repetition", type=int, choices=(1, 2, 3), required=True)
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--reason", default="")
    mode_group = parser.add_mutually_exclusive_group(required=True)
    mode_group.add_argument("--pilot", action="store_true",
                            help="Engineering run; never fills/freezes main-study slots")
    mode_group.add_argument("--main", action="store_true",
                            help="Run the next slot in the main recovery study")
    args = parser.parse_args()
    if args.attempt < 1 or args.attempt > 1 and not args.reason.strip():
        parser.error("An additional attempt requires --reason")
    mode = "pilot" if args.pilot else "main"
    slot = f"R{args.replicas}-{args.repetition}"
    label = f"P-{slot}" if args.pilot else slot
    parent = STUDY / "pilots" if args.pilot else STUDY
    directory = parent / f"{label}-attempt-{args.attempt}"
    if directory.exists():
        require(read(directory / "manifest.json").get("mode") == mode,
                "The existing record has a different/unclassified study role")
        print("Existing record; no preparation or stop was repeated.")
        print(json.dumps(read(directory / "manifest.json"), indent=2))
        return 0
    registry = read(ROOT / "results/analysis/load_comparison/run_registry.json")
    _, frozen = frozen_reference(registry)
    accepted = accepted_records() if args.main else {}
    if args.main:
        pending = next((item for item in ORDER if item not in accepted), None)
        require(slot == pending, f"Next unfinished recovery slot is {pending}, not {slot}")
    require(args.attempt == 1 or (parent / f"{label}-attempt-{args.attempt-1}"
                                 / "manifest.json").is_file(),
            "The preceding attempt record is missing")
    source_hashes = {name: digest(ROOT / name) for name in SOURCES}
    if accepted:
        first = next(accepted[slot][1] for slot in ORDER if slot in accepted)
        require(source_hashes == first["source_hashes"],
                "Recovery implementation/protocol differs from the first accepted run")
    directory.mkdir(parents=True)
    r = Recorder(directory, {
        "schema_version": 2, "protocol_version": VERSION, "label": label,
        "mode": mode, "included_in_main_comparison": False,
        "replicas": args.replicas, "repetition": args.repetition,
        "attempt": args.attempt, "attempt_reason": args.reason,
        "planned_order": ORDER, "execution_complete": False,
        "baseline_passed": False, "source_hashes": source_hashes,
        "frozen_load_source_hashes": frozen,
        "probe_policy": {"period_s": PERIOD, "socket_timeout_s": HTTP_TIMEOUT,
                         "concurrency": 1, "catch_up_bursts": False},
        "observation_s": SECONDS, "planned_stop_offset_s": FAULT_AT,
        "stop_grace_seconds": 1, "ready_hold_s": HOLD,
    })
    r.save(phase="preparation")
    print("Execution record:", directory / "manifest.json", flush=True)
    try:
        r.save(source_commit=r.capture(
            ["git", "rev-parse", "HEAD"], "source_commit").strip())
        r.capture(["git", "status", "--short"], "source_status")
        runtime_cli_version = r.capture(
            ["docker", "exec", NODE, "crictl", "--version"], "crictl_version").strip()
        r.capture(["docker", "exec", NODE, "crictl", "stop", "--help"],
                  "crictl_stop_help")
        if accepted:
            require(runtime_cli_version == first["crictl_version"],
                    "crictl version differs from the first accepted run")
        r.save(crictl_version=runtime_cli_version, python_version=sys.version)
        initial, deployment = prepare(r, args.replicas)
        result = observe(r, args.replicas, initial, deployment,
                         read(ROOT / "load/workload.json"))
        result["mode"] = mode
        result["post_collection_issues"] = []
        for name, command in (
            ("resources_after", KUBE + [
                "get", "deployment,service,hpa,pods", "-o", "json"]),
            ("events_after", KUBE + ["get", "events", "-o", "json"]),
            ("target_logs_after", KUBE + [
                "logs", r.manifest["target_pod"], "-c", "api",
                "--timestamps", "--tail=100"]),
            ("target_previous_logs", KUBE + [
                "logs", r.manifest["target_pod"], "-c", "api",
                "--previous", "--timestamps", "--tail=100"]),
        ):
            try:
                r.capture(command, name, 20)
            except Exception as exc:
                result["post_collection_issues"].append(
                    f"{name}: {type(exc).__name__}: {exc}")
        after = {name: digest(ROOT / name) for name in SOURCES}
        result["source_unchanged"] = source_hashes == after
        result["source_hashes_after"] = after
        result["comparison_eligible"] &= result["source_unchanged"]
        result["isolated_stop_comparison_eligible"] &= result["source_unchanged"]
        result["included_in_main_comparison"] = (
            args.main and result["comparison_eligible"])
        atomic_json(directory / "summary.json", result)
        r.save(phase="recorded", execution_complete=result["execution_complete"],
               comparison_eligible=result["comparison_eligible"],
               isolated_stop_comparison_eligible=result["isolated_stop_comparison_eligible"],
               included_in_main_comparison=result["included_in_main_comparison"],
               summary_sha256=digest(directory / "summary.json"),
               result=result)
    except (Exception, KeyboardInterrupt) as exc:
        r.stop_child()
        r.save(phase="failed", error=f"{type(exc).__name__}: {exc}")
    print("Execution manifest:", flush=True)
    print(json.dumps(r.manifest, indent=2, allow_nan=False))
    return 0 if r.manifest.get("comparison_eligible") else 1


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except (OSError, KeyError, ValueError, RuntimeError) as exc:
        print(f"Experiment was not started: {type(exc).__name__}: {exc}", file=sys.stderr)
        raise SystemExit(1)
