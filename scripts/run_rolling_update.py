"""Observe one v1-to-v2 rolling update through the existing Nginx service."""

import argparse
import copy
import http.client
import json
import math
from pathlib import Path
import subprocess
import sys
import threading
import time

from run_fixed_experiment import (
    Recorder, ROOT, SELECTOR, digest, frozen_reference, identities, read,
)
from run_container_recovery import (
    api_pods, atomic_json, nginx_identity, pod_ready, request_summary, status,
)
from rolling_images import attest_image

VERSION = "rolling-update-3"
KUBE = ["kubectl", "--context", "kind-sen421", "--request-timeout=10s",
        "-n", "sen421"]
NODE = "sen421-control-plane"
COUNT = 3
SECONDS = 300
UPDATE_AT = 60
UPDATE_LIMIT = 180
PERIOD = 1
HTTP_TIMEOUT = 2
HOLD = 10
MAX_GAP = 5
ORDER = ["U1", "U2", "U3"]
STUDY = ROOT / "results/experiments/rolling_update"
COLLECT = KUBE + ["get", "deployment,service,hpa,pods,replicasets", "-o", "json"]
DOCKER_IDS = {
    "v1": "sha256:0889c73ba3d309a8b80fa13d4bf861490f9eae91889bd4fd4881832758c4fd4c",
    "v2": "sha256:2312bd9eb223a5f6934cb1625875275f31bee6a7d83388ca17f21ac0b0baea01",
}
SOURCES = [
    "scripts/run_rolling_update.py", "tests/test_rolling_update.py",
    "scripts/rolling_images.py", "scripts/audit_rolling_images.py",
    "tests/test_rolling_images.py",
    "docs/rolling_update.md", "scripts/run_container_recovery.py",
    "scripts/run_fixed_experiment.py", "scripts/check_baseline.py",
    "scripts/run_load_pilot.py", "scripts/run_hpa_pilot.py",
    "scripts/prepare_rolling_image.sh", "Dockerfile.rollout-v2",
    "app/main.py", "load/workload.json", "load/locustfile.py",
    "load/hpa_locustfile.py", "requirements.load.txt",
    "k8s/nginx/default.conf", "results/preliminary/experiment_reference.json",
]


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def one(data, kind, name):
    items = [x for x in data["items"]
             if x["kind"] == kind and x["metadata"]["name"] == name]
    require(len(items) == 1, f"Expected exactly one {kind}/{name}")
    return items[0]


def container(spec):
    matches = [c for c in spec["containers"] if c["name"] == "api"]
    require(len(matches) == 1, "Expected exactly one api container specification")
    return matches[0]


def version_template(original, version):
    """Preserve the complete template except the three release fields."""
    require(version in ("v1", "v2"), "Unexpected release version")
    result = copy.deepcopy(original)
    api = container(result["spec"])
    variables = [item for item in api.get("env", [])
                 if item["name"] == "APP_VERSION"]
    require(len(variables) == 1 and "value" in variables[0]
            and "valueFrom" not in variables[0], "APP_VERSION must be a literal")
    api["image"] = f"sen421-ml:{version}"
    variables[0]["value"] = version
    result["metadata"].setdefault("labels", {})[
        "app.kubernetes.io/version"] = version
    return result


def patch_document(deployment, target_template):
    """Atomic spec precondition prevents overwriting a concurrent spec edit."""
    return [
        {"op": "test", "path": "/metadata/uid",
         "value": deployment["metadata"]["uid"]},
        {"op": "test", "path": "/spec", "value": deployment["spec"]},
        {"op": "replace", "path": "/spec/template", "value": target_template},
    ]


def check_strategy(deployment):
    spec = deployment["spec"]
    require(not spec.get("paused", False), "Deployment is paused")
    require(spec.get("strategy") == {
        "type": "RollingUpdate",
        "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0},
    }, "Expected maxSurge=1 and maxUnavailable=0")
    require(spec.get("minReadySeconds") == 5
            and spec.get("progressDeadlineSeconds") == 180,
            "Expected minReadySeconds=5 and progressDeadlineSeconds=180")


def pod_version(pod, template):
    api = container(pod["spec"])
    version = next((v for v in ("v1", "v2")
                    if api["image"] == f"sen421-ml:{v}"), None)
    require(version is not None, "Unexpected API image tag")
    expected = version_template(template, version)
    require(api == container(expected["spec"]), "API container settings changed")
    labels = pod["metadata"].get("labels", {})
    require(all(labels.get(k) == v for k, v in
                expected["metadata"]["labels"].items()),
            "API Pod labels do not match its release")
    return version


def check_controls(data, original, target, service, initial, patch_state, stamp):
    current = one(data, "Deployment", "sentiment-api")
    require(current["metadata"]["uid"] == original["metadata"]["uid"],
            "Deployment UID changed")
    allowed = [original["spec"]]
    if patch_state.get("attempted"):
        allowed.append(target)
    if (patch_state.get("complete")
            and stamp >= patch_state["finished_at_perf_counter_s"]):
        allowed = [target]
    require(current["spec"] in allowed,
            "Deployment spec changed outside the single planned update")
    expected_generation = original["metadata"]["generation"] + (
        current["spec"] == target)
    require(current["metadata"]["generation"] == expected_generation,
            "Deployment generation changed outside the single planned update")
    require(not any(x["kind"] == "HorizontalPodAutoscaler"
                    and x["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
                    for x in data["items"]), "An HPA targets the API")
    live_service = one(data, "Service", "sentiment-api")
    require(live_service["metadata"]["uid"] == service["metadata"]["uid"]
            and live_service["spec"] == service["spec"],
            "API Service identity or settings changed")
    require(nginx_identity({"items": [x for x in data["items"]
                                    if x["kind"] == "Pod"]}) == initial["nginx"],
            "Nginx identity or readiness changed")


def raw_probe(workload, host="127.0.0.1", port=8081):
    start = time.perf_counter()
    row = {"started_at_perf_counter_s": start, "started_at_epoch_s": time.time(),
           "status_code": None, "pod_name": None, "response_json": None,
           "transport_error": None}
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
        content = response.read(65537)
        require(len(content) <= 65536, "Response exceeded 64 KiB")
        row["response_excerpt"] = content[:2048].decode("utf-8", errors="replace")
        prediction = json.loads(content)
        # Keep malformed/non-finite application data as a failed probe, rather
        # than allowing it to break strict JSONL serialization in the worker.
        json.dumps(prediction, allow_nan=False)
        row["response_json"] = prediction
    except Exception as exc:
        row["transport_error"] = f"{type(exc).__name__}: {exc}"
    finally:
        connection.close()
        row["finished_at_perf_counter_s"] = time.perf_counter()
        row["finished_at_epoch_s"] = time.time()
        row["response_time_ms"] = (
            row["finished_at_perf_counter_s"] - start) * 1000
    return row


def evaluate_probe(raw, workload, versions):
    row = copy.deepcopy(raw)
    row.update(success=False, error=None)
    try:
        require(not row.get("transport_error"), row.get("transport_error"))
        require(row["status_code"] == 200, f"HTTP {row['status_code']}")
        require(row.get("pod_name") in versions, "Unknown/missing X-Pod-Name")
        body = row["response_json"]
        require(isinstance(body, dict), "Response is not a JSON object")
        expected_version = versions[row["pod_name"]]
        for key, value in (
            ("label", workload["expected_label"]),
            ("model_revision", workload["model_revision"]),
            ("app_version", expected_version),
        ):
            require(body.get(key) == value, f"Unexpected {key}")
        score = body.get("score")
        require(type(score) in (float, int) and math.isfinite(score)
                and 0 <= score <= 1, "Invalid score")
        row["success"] = True
    except Exception as exc:
        row["error"] = f"{type(exc).__name__}: {exc}"
    return row


def inspect_images(r):
    """Freeze Docker release identities and the node's independently resolved IDs."""
    result = {}
    for version in ("v1", "v2"):
        image = json.loads(r.capture(
            ["docker", "image", "inspect", f"sen421-ml:{version}"],
            f"docker_image_{version}"))[0]
        require(image["Id"] == DOCKER_IDS[version],
                f"{version} Docker image differs from the verified setup")
        runtime = json.loads(r.capture(
            ["docker", "exec", NODE, "crictl", "inspecti", f"sen421-ml:{version}"],
            f"node_image_{version}"))["status"]
        require(runtime.get("id"), f"{version} node image ID is missing")
        result[version] = {
            "docker_id": image["Id"], "node_id": runtime["id"],
            "layers": image["RootFS"]["Layers"],
        }
    require(result["v1"]["layers"] == result["v2"]["layers"],
            "v1/v2 filesystem layers differ")
    require(result["v1"]["node_id"] != result["v2"]["node_id"],
            "The node resolves v1 and v2 to the same image")
    # Confirm content access and configuration identities before preparing Pods.
    for version, image in result.items():
        attest_image(r, version, image["node_id"], image,
                     f"preflight_{version}_content")
    return result


def prepare(r):
    data = json.loads(r.capture(COLLECT, "resources_before"))
    check_strategy(one(data, "Deployment", "sentiment-api"))
    require(not any(x["kind"] == "HorizontalPodAutoscaler"
                    and x["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
                    and x["metadata"]["name"] != "sentiment-api"
                    for x in data["items"]), "An unexpected HPA targets the API")
    for name, args, limit in (
        ("disable_hpa", ["delete", "hpa", "sentiment-api", "--ignore-not-found"], 20),
        ("scale_to_zero", ["scale", "deployment/sentiment-api", "--replicas=0"], 20),
        ("delete_wait", ["wait", "--for=delete", "pod", "-l", SELECTOR,
                         "--timeout=120s"], 135),
    ):
        print("Preparation:", name, flush=True)
        print(r.capture(KUBE + args, name, limit), end="", flush=True)
    zero = json.loads(r.capture(
        KUBE + ["get", "deployment/sentiment-api", "-o", "json"], "zero_deployment"))
    target = version_template(zero["spec"]["template"], "v1")
    if zero["spec"]["template"] != target:
        patch_path = r.directory / "reset_to_v1_patch.json"
        atomic_json(patch_path, patch_document(zero, target))
        r.capture(KUBE + ["patch", "deployment/sentiment-api", "--type=json",
                          "--patch-file", str(patch_path), "-o", "json"],
                  "reset_to_v1")
    print(r.capture(KUBE + ["scale", "deployment/sentiment-api", "--replicas=3"],
                    "scale_to_three"), end="", flush=True)
    print(r.capture(KUBE + ["rollout", "status", "deployment/sentiment-api",
                           "--timeout=180s"], "initial_rollout", 195),
          end="", flush=True)
    for attempt in range(12):
        try:
            pods = json.loads(r.capture(
                KUBE + ["get", "pods", "-l", SELECTOR, "-o", "json"],
                f"metric_pods_{attempt:02d}"))
            names = set(identities(pods, COUNT))
            metrics = json.loads(r.capture(
                KUBE + ["get", "--raw",
                        "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"],
                f"metrics_{attempt:02d}"))
            if names <= {p["metadata"]["name"] for p in metrics["items"]}:
                break
        except (RuntimeError, KeyError, ValueError, subprocess.SubprocessError):
            pass
        print(f"Waiting for baseline metrics ({attempt+1}/12)...", flush=True)
        time.sleep(5)
    else:
        raise RuntimeError("Metrics unavailable before baseline")
    code = r.stream_child(
        [sys.executable, str(ROOT / "scripts/check_baseline.py"), "--case", "B"],
        "baseline", ROOT / "results/preliminary/baseline")
    require(code == 0 and r.manifest.get("baseline_dir"), "Baseline did not pass")
    baseline = ROOT / r.manifest["baseline_dir"]
    summary = read(baseline / "summary.json")
    require(summary["baseline_passed"] and summary["case"] == "B",
            "Wrong baseline case or result")
    require(read(baseline / "reference_used.json") == read(
        ROOT / "results/preliminary/experiment_reference.json"),
        "Baseline reference differs")
    data = json.loads(r.capture(COLLECT, "resources_after_baseline"))
    pods = {"items": [p for p in data["items"] if p["kind"] == "Pod"]}
    initial = summary["initial_identities"]
    require(identities(api_pods(pods), COUNT) == initial["api"]
            and nginx_identity(pods) == initial["nginx"],
            "Identity or readiness changed after baseline")
    deployment = one(data, "Deployment", "sentiment-api")
    service = one(data, "Service", "sentiment-api")
    check_strategy(deployment)
    require(deployment["spec"]["replicas"] == COUNT
            and deployment["spec"]["template"] == version_template(
                deployment["spec"]["template"], "v1"), "Initial release is not v1")
    for pod in api_pods(pods)["items"]:
        require(pod_version(pod, deployment["spec"]["template"]) == "v1",
                "Initial Pod release mismatch")
    target = copy.deepcopy(deployment["spec"])
    target["template"] = version_template(target["template"], "v2")
    selector = service["spec"].get("selector", {})
    require(selector and all(target["template"]["metadata"]["labels"].get(k) == v
                             for k, v in selector.items()),
            "Service selector would exclude the v2 Pods")
    patch_path = r.directory / "update_to_v2_patch.json"
    atomic_json(patch_path, patch_document(deployment, target["template"]))
    dry = json.loads(r.capture(KUBE + [
        "patch", "deployment/sentiment-api", "--type=json", "--patch-file",
        str(patch_path), "--dry-run=server", "-o", "json"], "server_dry_run"))
    require(dry["spec"] == target, "Server dry run changed additional settings")
    r.save(baseline_passed=True, baseline_summary_sha256=digest(
        baseline / "summary.json"), initial_identities=initial,
        initial_deployment=deployment, initial_service=service,
        target_spec=target, update_patch_sha256=digest(patch_path))
    return initial, deployment, service, target


def analyze(frames, raw_rows, initial, deployment, service, target, patch_state,
            origin, origin_wall, observation_end, workload, probe_state,
            *, completed=True, update_limit=UPDATE_LIMIT, hold=HOLD):
    issues, functional, versions, pod_names = [], [], {}, {}
    valid_frames = []
    lifecycle = {}
    previous = origin
    differences = []
    ready_at = completed_at = removed_at = stable_at = confirmed_at = None
    streak = None
    peak_objects = peak_nonterminating = 0
    minimum_ready = None
    update_start = patch_state.get("started_at_perf_counter_s")
    boundary = min(observation_end, (update_start + update_limit)
                   if update_start is not None else observation_end)
    old_uids = {x["uid"] for x in initial["api"].values()}
    all_rs = {x["metadata"]["uid"]: x
              for f in frames for x in f.get("resources", {}).get("items", [])
              if x["kind"] == "ReplicaSet"}
    for frame in frames:
        stamp = frame["finished_perf_counter_s"]
        if stamp > observation_end:
            continue
        if stamp - previous > MAX_GAP:
            issues.append("Observation gap exceeded five seconds")
            streak = None
        previous = stamp
        differences.append(frame["collected_at_epoch_s"] - origin_wall - (stamp-origin))
        if frame.get("issue") or not frame.get("resources"):
            issues.append("A resource observation failed")
            streak = None
            continue
        data = frame["resources"]
        try:
            check_controls(data, deployment, target, service, initial,
                           patch_state, frame["started_perf_counter_s"])
            pods = api_pods({"items": [p for p in data["items"]
                                      if p["kind"] == "Pod"]})["items"]
            classified = []
            for pod in pods:
                name, uid = pod["metadata"]["name"], pod["metadata"]["uid"]
                version = pod_version(pod, deployment["spec"]["template"])
                require(name not in pod_names or pod_names[name] == uid,
                        "A backend Pod name was reused for another UID")
                pod_names[name], versions[name] = uid, version
                owners = [o for o in pod["metadata"].get("ownerReferences", [])
                          if o.get("controller")]
                require(len(owners) == 1 and owners[0]["kind"] == "ReplicaSet",
                        "API Pod has no unique ReplicaSet controller")
                rs = all_rs.get(owners[0]["uid"])
                require(rs is not None and any(
                    o.get("controller") and o["kind"] == "Deployment"
                    and o["uid"] == deployment["metadata"]["uid"]
                    for o in rs["metadata"].get("ownerReferences", [])),
                    "API Pod does not belong to the expected Deployment")
                current = status(pod)
                if current.get("restartCount", 0):
                    key = (uid, current.get("containerID"),
                           current.get("restartCount"))
                    lifecycle[key] = {"pod_name": name, "uid": uid,
                                      "restart_count": current["restartCount"],
                                      "container_id": current.get("containerID"),
                                      "observed_offset_s": stamp-origin}
                classified.append((pod, version))
            if update_start is None or stamp < update_start:
                require(identities({"items": pods}, COUNT) == initial["api"],
                        "Initial API identities or readiness changed")
            live = [(p, v) for p, v in classified
                    if not p["metadata"].get("deletionTimestamp")]
            ready_v2 = [p for p, v in live if v == "v2" and pod_ready(p)
                        and status(p).get("ready")
                        and status(p).get("state", {}).get("running") is not None
                        and status(p).get("containerID") and status(p).get("imageID")]
            ready_total = sum(pod_ready(p) and bool(status(p).get("ready"))
                              for p, _ in live)
            peak_objects = max(peak_objects, len(pods))
            peak_nonterminating = max(peak_nonterminating, len(live))
            minimum_ready = (ready_total if minimum_ready is None
                             else min(minimum_ready, ready_total))
            valid_frames.append(frame)
            if update_start is None or stamp < update_start or stamp > boundary:
                continue
            new_ready = len(live) == COUNT and len(ready_v2) == COUNT
            if new_ready and ready_at is None:
                ready_at = stamp
            if (not any(v == "v1" or p["metadata"]["uid"] in old_uids
                        for p, v in classified) and removed_at is None):
                removed_at = stamp
            current_deployment = one(data, "Deployment", "sentiment-api")
            state = current_deployment.get("status", {})
            converged = (
                patch_state.get("complete") and new_ready
                and current_deployment["spec"] == target
                and state.get("observedGeneration", 0) >= patch_state["generation"]
                and state.get("updatedReplicas", 0) == COUNT
                and state.get("replicas", 0) == COUNT
                and state.get("availableReplicas", 0) == COUNT
                and state.get("unavailableReplicas", 0) == 0)
            if converged:
                if completed_at is None:
                    completed_at = stamp
                if streak is None:
                    streak = stamp
                if stamp-streak >= hold and confirmed_at is None:
                    stable_at, confirmed_at = streak, stamp
            else:
                streak = None
            if any(c.get("reason") == "ProgressDeadlineExceeded"
                   for c in state.get("conditions", [])):
                functional.append("Deployment reported ProgressDeadlineExceeded")
        except (RuntimeError, KeyError, ValueError, StopIteration) as exc:
            issues.append(f"{type(exc).__name__}: {exc}")
            streak = None
    if observation_end-previous > MAX_GAP:
        issues.append("Trailing observation gap exceeded five seconds")
    max_clock = max((abs(x) for x in differences), default=0)
    if max_clock > 1:
        issues.append("Wall-clock/monotonic divergence exceeded one second")
    if not completed:
        issues.append("The fixed observation window was not completed")
    if not patch_state.get("complete"):
        issues.append("The update patch was not acknowledged and verified")
    if (probe_state.get("worker_error") or
            probe_state["attempts_started"] != len(raw_rows)
            or probe_state["attempts_recorded"] != len(raw_rows)):
        issues.append("Probe worker or request accounting problem")
    evaluated = [evaluate_probe(row, workload, versions) for row in raw_rows]
    pre = [row for row in evaluated if update_start is None
           or row["started_at_perf_counter_s"] < update_start]
    if not pre or any(not row["success"] for row in pre):
        issues.append("The pre-update probe period was not healthy")
    post = [row for row in evaluated if update_start is not None
            and row["started_at_perf_counter_s"] >= update_start]
    limited = [row for row in post
               if row["started_at_perf_counter_s"] < boundary]
    if any(not row["success"] for row in post):
        functional.append("One or more probes failed after the update request")
    if lifecycle:
        functional.append("An API container restart was observed")
    if completed_at is None:
        functional.append("Deployment completion was not observed within the limit")
    if confirmed_at is None:
        functional.append("Ten-second completion stability was not confirmed")
    if removed_at is None:
        functional.append("Removal of every old Pod object was not observed within the limit")
    if minimum_ready is not None and minimum_ready < COUNT:
        functional.append("Fewer than three Ready API Pods were observed")
    def elapsed(stamp):
        return stamp-update_start if stamp is not None and update_start is not None else None
    result = {
        "protocol_version": VERSION, "execution_complete": completed,
        "comparison_eligible": not issues,
        "measurement_issues": sorted(set(issues)),
        "functional_success": not functional,
        "functional_issues": sorted(set(functional)),
        "update": patch_state.copy(), "update_limit_s": update_limit,
        "update_time_s": elapsed(completed_at),
        "update_time_right_censored": completed_at is None,
        "censor_after_s": (boundary-update_start if update_start is not None else None),
        "first_three_v2_ready_after_update_s": elapsed(ready_at),
        "all_old_pod_objects_removed_after_update_s": elapsed(removed_at),
        "stable_completion_streak_started_after_update_s": elapsed(stable_at),
        "stable_completion_confirmed_after_update_s": elapsed(confirmed_at),
        "completion_hold_s": hold,
        "minimum_observed_ready_api_pods": minimum_ready,
        "peak_observed_api_pod_objects": peak_objects,
        "peak_observed_nonterminating_api_pods": peak_nonterminating,
        "observations": len(valid_frames),
        "clock_max_wall_minus_monotonic_abs_s": max_clock,
        "probe_accounting": probe_state.copy(),
        "all_probes": request_summary(evaluated),
        "pre_update_probes": request_summary(pre),
        "post_update_probes": request_summary(post),
        "first_180_seconds_after_update_probes": request_summary(limited),
        "observed_backend_versions": versions,
        "api_container_restart_observations": list(lifecycle.values()),
    }
    return result, evaluated


def observe(r, initial, deployment, service, target, workload,
            *, seconds=SECONDS, update_at=UPDATE_AT, period=PERIOD,
            update_limit=UPDATE_LIMIT, hold=HOLD):
    stopped = threading.Event()
    rows, frames = [], []
    accounting = {"attempts_started": 0, "attempts_recorded": 0, "skipped_slots": 0}
    update = {"attempted": False, "complete": False, "planned_offset_s": update_at}
    origin, epoch = time.perf_counter(), time.time()
    deadline = origin + seconds
    r.save(phase="observation", observation_started_at_perf_counter_s=origin,
           observation_started_at_epoch_s=epoch, collection_command=COLLECT)
    initial_versions = {name: "v1" for name in initial["api"]}

    def probes():
        scheduled = origin
        try:
            with (r.directory / "probe_requests.jsonl").open("x", buffering=1) as stream:
                while scheduled < deadline and not stopped.is_set():
                    if stopped.wait(max(0, scheduled-time.perf_counter())):
                        break
                    if time.perf_counter() >= deadline:
                        break
                    accounting["attempts_started"] += 1
                    row = raw_probe(workload)
                    row.update(attempt_id=accounting["attempts_started"],
                               scheduled_offset_s=scheduled-origin)
                    rows.append(row)
                    stream.write(json.dumps(row, allow_nan=False) + "\n")
                    accounting["attempts_recorded"] += 1
                    scheduled += period
                    while scheduled < min(time.perf_counter(), deadline):
                        accounting["skipped_slots"] += 1
                        scheduled += period
        except Exception as exc:
            accounting["worker_error"] = f"{type(exc).__name__}: {exc}"

    def change_release():
        try:
            if stopped.wait(max(0, origin+update_at-time.perf_counter())):
                return
            check_started = time.perf_counter()
            live = json.loads(r.capture(COLLECT, "immediately_before_update", 20))
            require(time.perf_counter()-check_started <= MAX_GAP,
                    "The immediate pre-update collection took over five seconds")
            check_controls(live, deployment, target, service, initial, {}, 0)
            live_pods = {"items": [x for x in live["items"] if x["kind"] == "Pod"]}
            require(identities(api_pods(live_pods), COUNT) == initial["api"],
                    "Initial API identities/readiness changed before update")
            previous = origin
            prefix = list(frames)
            require(prefix, "No pre-update resource observations were recorded")
            for frame in prefix:
                require(not frame.get("issue"), "Pre-update resource collection failed")
                stamp = frame["finished_perf_counter_s"]
                require(stamp-previous <= MAX_GAP,
                        "A pre-update observation gap exceeded five seconds")
                require(abs(frame["collected_at_epoch_s"]-epoch-(stamp-origin)) <= 1,
                        "Pre-update wall-clock/monotonic divergence exceeded one second")
                previous = stamp
                check_controls(frame["resources"], deployment, target, service,
                               initial, {}, 0)
                pods = {"items": [x for x in frame["resources"]["items"]
                                  if x["kind"] == "Pod"]}
                require(identities(api_pods(pods), COUNT) == initial["api"],
                        "A pre-update identity/readiness observation changed")
            require(time.perf_counter()-previous <= MAX_GAP,
                    "The last pre-update observation is not fresh")
            completed_probes = list(rows)
            require(completed_probes and all(evaluate_probe(
                row, workload, initial_versions)["success"]
                for row in completed_probes), "Pre-update probes are not healthy")
            patch_path = r.directory / "update_to_v2_patch.json"
            require(read(patch_path) == patch_document(deployment, target["template"]),
                    "The prepared update patch changed")
            if r.manifest.get("source_hashes"):
                require({name: digest(ROOT / name) for name in SOURCES}
                        == r.manifest["source_hashes"],
                        "Experiment sources changed before the update request")
            if stopped.is_set():
                return
            update.update(attempted=True,
                          started_at_perf_counter_s=time.perf_counter(),
                          started_at_epoch_s=time.time())
            atomic_json(r.directory / "update.json", update.copy())
            print("Requesting the single atomic v1 -> v2 template update...", flush=True)
            changed = json.loads(r.capture(KUBE + [
                "patch", "deployment/sentiment-api", "--type=json", "--patch-file",
                str(r.directory / "update_to_v2_patch.json"), "-o", "json"],
                "update_patch", 20))
            require(changed["metadata"]["uid"] == deployment["metadata"]["uid"]
                    and changed["spec"] == target
                    and changed["metadata"]["generation"]
                    == deployment["metadata"]["generation"] + 1,
                    "Patch response identity/spec/generation mismatch")
            update.update(complete=True, generation=changed["metadata"]["generation"],
                          finished_at_perf_counter_s=time.perf_counter(),
                          finished_at_epoch_s=time.time())
            print("Patch acknowledged; observing new Pods and service probes.", flush=True)
        except Exception as exc:
            update["error"] = f"{type(exc).__name__}: {exc}"
            print("Update request issue:", update["error"], flush=True)
            if not update["attempted"]:
                stopped.set()
        finally:
            atomic_json(r.directory / "update.json", update.copy())

    workers = [threading.Thread(target=probes, daemon=True),
               threading.Thread(target=change_release, daemon=True)]
    for worker in workers:
        worker.start()
    complete, interrupted, next_print = False, None, origin
    try:
        with (r.directory / "resource_observations.jsonl").open("x", buffering=1) as stream:
            while time.perf_counter() < deadline and not stopped.is_set():
                cycle = time.perf_counter()
                frame = {"started_perf_counter_s": cycle}
                try:
                    response = subprocess.run(COLLECT, cwd=ROOT, capture_output=True,
                                              text=True, timeout=20)
                    frame.update(returncode=response.returncode, stderr=response.stderr)
                    require(response.returncode == 0, "Resource collection failed")
                    frame["resources"] = json.loads(response.stdout)
                except Exception as exc:
                    frame["issue"] = f"{type(exc).__name__}: {exc}"
                frame.update(finished_perf_counter_s=time.perf_counter(),
                             collected_at_epoch_s=time.time())
                frames.append(frame)
                stream.write(json.dumps(frame, allow_nan=False) + "\n")
                if time.perf_counter() >= next_print:
                    pods = {"items": [x for x in frame.get(
                        "resources", {"items": []})["items"] if x["kind"] == "Pod"]}
                    ready = sum(pod_ready(p) for p in api_pods(pods)["items"])
                    print(f"Observation {time.perf_counter()-origin:.1f}s: "
                          f"Ready={ready}, probes={len(rows)}", flush=True)
                    next_print = time.perf_counter()+15
                stopped.wait(min(max(0, deadline-time.perf_counter()),
                                 max(0, period-(time.perf_counter()-cycle))))
        complete = time.perf_counter() >= deadline
    except (Exception, KeyboardInterrupt) as exc:
        interrupted = f"{type(exc).__name__}: {exc}"
    finally:
        stopped.set()
        for worker in workers:
            worker.join(timeout=25)
        if any(worker.is_alive() for worker in workers):
            accounting["worker_error"] = "An observation worker did not finish"
    result, evaluated = analyze(
        frames, rows, initial, deployment, service, target, update,
        origin, epoch, deadline, workload, accounting, completed=complete,
        update_limit=update_limit, hold=hold)
    if interrupted:
        result["interrupted"] = interrupted
    with (r.directory / "evaluated_probes.jsonl").open("x") as stream:
        for row in evaluated:
            stream.write(json.dumps(row, allow_nan=False) + "\n")
    return result, frames


def attest_runtime_images(r, frames, image_identities):
    """Verify content digests; an import repository alias need not be registered."""
    observed = {}
    for frame in frames:
        for pod in frame.get("resources", {}).get("items", []):
            if (pod.get("kind") != "Pod" or
                    pod["metadata"].get("labels", {}).get(
                        "app.kubernetes.io/name") != "sentiment-api"):
                continue
            tag = container(pod["spec"])["image"]
            version = next((v for v in ("v1", "v2")
                            if tag == f"sen421-ml:{v}"), None)
            image_ref = status(pod).get("imageID")
            if version and image_ref:
                observed[(version, image_ref)] = None
    records, issues = [], []
    for index, (version, image_ref) in enumerate(observed):
        record = {"version": version, "observed_image_id": image_ref}
        try:
            record = attest_image(r, version, image_ref, image_identities[version],
                                  f"observed_image_{index:02d}")
        except Exception as exc:
            issues.append(f"Image attestation: {type(exc).__name__}: {exc}")
            record["issue"] = issues[-1]
        records.append(record)
    if not any(record["version"] == "v1" for record in records):
        issues.append("No observed v1 runtime image could be audited")
    return records, issues


def accepted_records():
    selected = {}
    for label in ORDER:
        candidates = []
        for path in STUDY.glob(f"{label}-attempt-*/manifest.json"):
            record = read(path)
            if (record.get("mode") == "main" and record.get("execution_complete")
                    and record.get("comparison_eligible")
                    and record.get("included_in_main_comparison")):
                summary_path = path.parent / "summary.json"
                require(record.get("protocol_version") == VERSION,
                        "A main rolling record uses another protocol")
                require(digest(summary_path) == record["summary_sha256"]
                        and read(summary_path) == record["result"],
                        "A selected rolling summary changed")
                candidates.append((record["attempt"], path, record))
        if candidates:
            _, path, record = min(candidates, key=lambda value: value[0])
            selected[label] = (path, record)
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    role = parser.add_mutually_exclusive_group(required=True)
    role.add_argument("--pilot", action="store_true")
    role.add_argument("--main", action="store_true")
    parser.add_argument("--repetition", type=int, choices=(1, 2, 3), required=True)
    parser.add_argument("--attempt", type=int, default=1)
    parser.add_argument("--reason", default="")
    args = parser.parse_args()
    if args.attempt < 1 or args.attempt > 1 and not args.reason.strip():
        parser.error("An additional attempt requires --reason")
    mode = "pilot" if args.pilot else "main"
    slot = f"U{args.repetition}"
    label = f"P-{slot}" if args.pilot else slot
    parent = STUDY / "pilots" if args.pilot else STUDY
    directory = parent / f"{label}-attempt-{args.attempt}"
    if directory.exists():
        record = read(directory / "manifest.json")
        require(record.get("mode") == mode, "Existing record has another study role")
        print("Existing record; preparation and update were not repeated.")
        print(json.dumps(record, indent=2))
        return 0
    selected = accepted_records() if args.main else {}
    if args.main:
        pending = next((label for label in ORDER if label not in selected), None)
        require(slot == pending, f"Next unfinished rolling slot is {pending}, not {slot}")
    require(args.attempt == 1 or (parent / f"{label}-attempt-{args.attempt-1}"
                                 / "manifest.json").is_file(),
            "The preceding attempt record is missing")
    registry = read(ROOT / "results/analysis/load_comparison/run_registry.json")
    _, frozen = frozen_reference(registry)
    sources = {name: digest(ROOT / name) for name in SOURCES}
    first = next((selected[label][1] for label in ORDER if label in selected), None)
    if first:
        require(sources == first["source_hashes"],
                "Rolling sources/protocol changed after the first main run")
    directory.mkdir(parents=True)
    r = Recorder(directory, {
        "schema_version": 1, "protocol_version": VERSION, "label": label,
        "mode": mode, "repetition": args.repetition, "attempt": args.attempt,
        "attempt_reason": args.reason, "planned_order": ORDER,
        "execution_complete": False, "included_in_main_comparison": False,
        "baseline_passed": False, "replicas": COUNT, "source_hashes": sources,
        "frozen_load_source_hashes": frozen, "observation_s": SECONDS,
        "planned_update_offset_s": UPDATE_AT, "update_limit_s": UPDATE_LIMIT,
        "probe_policy": {"period_s": PERIOD, "socket_timeout_s": HTTP_TIMEOUT,
                         "concurrency": 1, "catch_up_bursts": False},
        "completion_hold_s": HOLD, "maximum_observation_gap_s": MAX_GAP,
    })
    r.save(phase="preparation")
    print("Execution record:", directory / "manifest.json", flush=True)
    try:
        r.save(source_commit=r.capture(
            ["git", "rev-parse", "HEAD"], "source_commit").strip(),
            python_version=sys.version)
        r.capture(["git", "status", "--short"], "source_status")
        images = inspect_images(r)
        node = json.loads(r.capture(["docker", "inspect", NODE], "node_inspect"))[0]
        controls = {key: node["HostConfig"].get(key)
                    for key in ("NanoCpus", "Memory", "MemorySwap")}
        if first:
            require(images == first["image_identities"],
                    "Release image identities changed after the first main run")
            require(controls == first["node_limits"],
                    "kind node limits changed after the first main run")
        r.save(image_identities=images, node_limits=controls)
        initial, deployment, service, target = prepare(r)
        if first:
            require(deployment["spec"] == first["initial_deployment"]["spec"]
                    and service["spec"] == first["initial_service"]["spec"],
                    "Initial Deployment or Service settings differ from the first main run")
        result, frames = observe(
            r, initial, deployment, service, target, read(ROOT / "load/workload.json"))
        attestations, attestation_issues = attest_runtime_images(r, frames, images)
        result["runtime_image_attestations"] = attestations
        result["measurement_issues"].extend(attestation_issues)
        result["post_collection_issues"] = []
        for name, command in (
            ("resources_after", COLLECT),
            ("events_after", KUBE + ["get", "events", "-o", "json"]),
            ("api_logs_after", KUBE + ["logs", "-l", SELECTOR, "-c", "api",
                                     "--prefix", "--timestamps", "--tail=100",
                                     "--max-log-requests=10"]),
        ):
            try:
                r.capture(command, name, 25)
            except Exception as exc:
                result["post_collection_issues"].append(
                    f"{name}: {type(exc).__name__}: {exc}")
        after = {name: digest(ROOT / name) for name in SOURCES}
        result["source_unchanged"] = after == sources
        result["source_hashes_after"] = after
        if not result["source_unchanged"]:
            result["measurement_issues"].append("Sources changed during the experiment")
        result["comparison_eligible"] = not result["measurement_issues"]
        result["mode"] = mode
        result["included_in_main_comparison"] = args.main and result["comparison_eligible"]
        for filename in ("resource_observations.jsonl", "probe_requests.jsonl",
                         "evaluated_probes.jsonl", "update.json",
                         "update_to_v2_patch.json"):
            path = directory / filename
            if path.is_file():
                result.setdefault("artifact_sha256", {})[filename] = digest(path)
        atomic_json(directory / "summary.json", result)
        r.save(phase="recorded", execution_complete=result["execution_complete"],
               comparison_eligible=result["comparison_eligible"],
               included_in_main_comparison=result["included_in_main_comparison"],
               summary_sha256=digest(directory / "summary.json"), result=result)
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
