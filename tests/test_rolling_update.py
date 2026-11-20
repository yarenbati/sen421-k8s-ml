"""Offline instrument checks; no Docker or Kubernetes commands are executed."""

import copy
from contextlib import ExitStack, redirect_stdout, redirect_stderr
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
from pathlib import Path
import sys
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_rolling_update as rolling


WORKLOAD = {"text_unit": "fixed text ", "repetitions": 2,
            "expected_label": "POSITIVE", "app_version": "v1",
            "model_revision": "fixed-model"}
TEMPLATE = {
    "metadata": {"labels": {"app.kubernetes.io/name": "sentiment-api",
                            "app.kubernetes.io/version": "v1"}},
    "spec": {"restartPolicy": "Always", "containers": [{
        "name": "api", "image": "sen421-ml:v1", "imagePullPolicy": "Never",
        "env": [{"name": "APP_VERSION", "value": "v1"},
                {"name": "TMPDIR", "value": "/tmp"}],
        "resources": {"limits": {"cpu": "1"}},
    }]},
}
DEPLOYMENT = {
    "kind": "Deployment", "metadata": {"name": "sentiment-api", "uid": "dep",
                                      "generation": 10},
    "spec": {"replicas": 3, "template": TEMPLATE, "minReadySeconds": 5,
             "progressDeadlineSeconds": 180,
             "strategy": {"type": "RollingUpdate",
                          "rollingUpdate": {"maxSurge": 1, "maxUnavailable": 0}}},
    "status": {"observedGeneration": 10, "updatedReplicas": 3,
               "replicas": 3, "availableReplicas": 3},
}
SERVICE = {"kind": "Service", "metadata": {"name": "sentiment-api", "uid": "svc"},
           "spec": {"selector": {"app.kubernetes.io/name": "sentiment-api"},
                    "ports": [{"port": 8000}]}}
TARGET = copy.deepcopy(DEPLOYMENT["spec"])
TARGET["template"] = rolling.version_template(TEMPLATE, "v2")


def api_pod(index, version="v1", *, ready=True, deleting=False, restarts=0):
    name = f"{version}-pod-{index}"
    pod = {
        "kind": "Pod",
        "metadata": {"name": name, "uid": "uid-"+name,
                     "labels": copy.deepcopy(rolling.version_template(
                         TEMPLATE, version)["metadata"]["labels"]),
                     "ownerReferences": [{"kind": "ReplicaSet", "uid": "rs-"+version,
                                          "controller": True}]},
        "spec": copy.deepcopy(rolling.version_template(TEMPLATE, version)["spec"]),
        "status": {"phase": "Running", "conditions": [
            {"type": "Ready", "status": "True" if ready else "False"}],
            "containerStatuses": [{"name": "api", "containerID": "cid-"+name,
                                   "imageID": "image-"+version, "ready": ready,
                                   "restartCount": restarts, "state": {"running": {}}}]},
    }
    if deleting:
        pod["metadata"]["deletionTimestamp"] = "recorded"
    return pod


def nginx():
    return {
        "kind": "Pod", "metadata": {"name": "nginx", "uid": "nginx-uid",
                                  "labels": {"app": "nginx-proxy"}},
        "status": {"phase": "Running", "conditions": [
            {"type": "Ready", "status": "True"}], "containerStatuses": [{
                "name": "nginx-unprivileged", "containerID": "nginx-cid",
                "imageID": "nginx-image", "ready": True}]},
    }


INITIAL = {
    "api": rolling.identities({"items": [api_pod(i) for i in range(3)]}, 3),
    "nginx": rolling.nginx_identity({"items": [nginx()]}),
}


def resources(version="v1", *, available=3, old_terminating=False):
    dep = copy.deepcopy(DEPLOYMENT)
    if version == "v2":
        dep["spec"] = copy.deepcopy(TARGET)
        dep["metadata"]["generation"] = 11
        dep["status"]["observedGeneration"] = 11
    dep["status"]["availableReplicas"] = available
    items = [dep, copy.deepcopy(SERVICE), nginx()]
    for release in ("v1", "v2"):
        items.append({"kind": "ReplicaSet", "metadata": {
            "name": "rs-"+release, "uid": "rs-"+release,
            "ownerReferences": [{"kind": "Deployment", "uid": "dep",
                                 "controller": True}]}})
    items.extend(api_pod(i, version) for i in range(3))
    if old_terminating:
        items.extend(api_pod(i, "v1", deleting=True) for i in range(3))
    return {"items": items}


def frame(stamp, version="v2", **options):
    return {"started_perf_counter_s": stamp-.05, "finished_perf_counter_s": stamp,
            "collected_at_epoch_s": 100+stamp,
            "resources": resources(version, **options)}


def probe(stamp, version="v1"):
    return {
        "started_at_perf_counter_s": stamp,
        "finished_at_perf_counter_s": stamp+.1,
        "response_time_ms": 100, "status_code": 200,
        "pod_name": f"{version}-pod-0", "transport_error": None,
        "response_json": {"label": "POSITIVE", "app_version": version,
                          "model_revision": "fixed-model", "score": .99},
    }


UPDATE = {"attempted": True, "complete": True, "generation": 11,
          "started_at_perf_counter_s": 1, "finished_at_perf_counter_s": 1.1}


def regular_frames():
    return [frame(.5, "v1")] + [
        frame(i+.5, available=0 if i < 3 else 3, old_terminating=i < 5)
        for i in range(1, 21)]


def analyze(frames=None, rows=None, **options):
    rows = [probe(.1), probe(2, "v2")] if rows is None else rows
    accounting = {"attempts_started": len(rows), "attempts_recorded": len(rows),
                  "skipped_slots": 0}
    return rolling.analyze(
        regular_frames() if frames is None else frames, rows, INITIAL,
        DEPLOYMENT, SERVICE, TARGET, UPDATE, 0, 100, 20.6,
        WORKLOAD, accounting, **options)[0]


class InstrumentTests(unittest.TestCase):
    def test_atomic_template_update_keeps_replicas_and_other_settings(self):
        original = copy.deepcopy(TEMPLATE)
        target = rolling.version_template(original, "v2")
        self.assertEqual(original, TEMPLATE)
        self.assertEqual(target["spec"]["containers"][0]["env"][1],
                         {"name": "TMPDIR", "value": "/tmp"})
        document = rolling.patch_document(DEPLOYMENT, target)
        self.assertEqual([x["op"] for x in document], ["test", "test", "replace"])
        self.assertEqual(document[1]["value"]["replicas"], 3)
        self.assertEqual(document[2]["path"], "/spec/template")
        self.assertEqual(target["spec"]["containers"][0]["image"], "sen421-ml:v2")
        self.assertEqual(target["spec"]["containers"][0]["env"][0]["value"], "v2")
        self.assertEqual(target["metadata"]["labels"]["app.kubernetes.io/version"], "v2")

    def test_ready_available_and_old_deletion_have_separate_times(self):
        result = analyze()
        self.assertTrue(result["comparison_eligible"], result["measurement_issues"])
        self.assertEqual(result["first_three_v2_ready_after_update_s"], .5)
        self.assertEqual(result["update_time_s"], 2.5)
        self.assertEqual(result["all_old_pod_objects_removed_after_update_s"], 4.5)
        self.assertEqual(result["stable_completion_confirmed_after_update_s"], 12.5)

    def test_terminating_objects_can_exceed_surge_without_invalidating_run(self):
        result = analyze()
        self.assertEqual(result["peak_observed_api_pod_objects"], 6)
        self.assertEqual(result["peak_observed_nonterminating_api_pods"], 3)
        self.assertTrue(result["comparison_eligible"])

    def test_application_failures_are_kept_without_invalidating_measurements(self):
        bad = probe(3, "v2")
        bad["status_code"] = 502
        result = analyze(rows=[probe(.1), bad])
        self.assertTrue(result["comparison_eligible"])
        self.assertFalse(result["functional_success"])
        self.assertEqual(result["post_update_probes"]["errors"], 1)
        self.assertEqual(result["all_probes"]["successful_latency_ms"]["n"], 1)

    def test_wrong_version_on_new_backend_is_a_service_failure(self):
        bad = probe(3, "v2")
        bad["response_json"]["app_version"] = "v1"
        result = analyze(rows=[probe(.1), bad])
        self.assertTrue(result["comparison_eligible"])
        self.assertEqual(result["post_update_probes"]["errors"], 1)

    def test_old_response_is_valid_during_transition(self):
        result = analyze(rows=[probe(.1), probe(3), probe(4, "v2")])
        self.assertEqual(result["all_probes"]["errors"], 0)

    def test_unknown_backend_and_boolean_score_are_rejected(self):
        row = probe(3, "v2")
        row["pod_name"] = "unobserved"
        self.assertFalse(rolling.evaluate_probe(
            row, WORKLOAD, {"v2-pod-0": "v2"})["success"])
        row = probe(3, "v2")
        row["response_json"]["score"] = True
        self.assertFalse(rolling.evaluate_probe(
            row, WORKLOAD, {"v2-pod-0": "v2"})["success"])

    def test_changed_image_settings_are_global_integrity_issues(self):
        frames = regular_frames()
        pod = next(p for p in frames[8]["resources"]["items"]
                   if p.get("kind") == "Pod" and p["metadata"]["name"] == "v2-pod-0")
        pod["spec"]["containers"][0]["resources"]["limits"]["cpu"] = "2"
        result = analyze(frames)
        self.assertFalse(result["comparison_eligible"])
        self.assertTrue(any("container settings changed" in x
                            for x in result["measurement_issues"]))

    def test_hpa_or_service_change_invalidates_comparison(self):
        for modification in ("hpa", "service"):
            with self.subTest(modification=modification):
                frames = regular_frames()
                if modification == "hpa":
                    frames[8]["resources"]["items"].append({
                        "kind": "HorizontalPodAutoscaler",
                        "spec": {"scaleTargetRef": {"name": "sentiment-api"}}})
                else:
                    rolling.one(frames[8]["resources"], "Service",
                                "sentiment-api")["spec"]["ports"][0]["port"] = 9000
                self.assertFalse(analyze(frames)["comparison_eligible"])

    def test_unplanned_generation_change_is_a_global_integrity_issue(self):
        frames = regular_frames()
        rolling.one(frames[8]["resources"], "Deployment",
                    "sentiment-api")["metadata"]["generation"] = 13
        result = analyze(frames)
        self.assertFalse(result["comparison_eligible"])
        self.assertTrue(any("generation changed" in x
                            for x in result["measurement_issues"]))

    def test_prefault_identity_change_is_not_ignored(self):
        frames = regular_frames()
        pod = next(p for p in frames[0]["resources"]["items"]
                   if p.get("kind") == "Pod" and p["metadata"]["name"] == "v1-pod-0")
        pod["status"]["containerStatuses"][0]["containerID"] = "replacement"
        self.assertFalse(analyze(frames)["comparison_eligible"])

    def test_observation_gap_breaks_hold_and_is_an_integrity_issue(self):
        frames = [f for f in regular_frames()
                  if not 5 <= f["finished_perf_counter_s"] <= 11]
        result = analyze(frames)
        self.assertFalse(result["comparison_eligible"])
        self.assertIsNone(result["stable_completion_confirmed_after_update_s"])

    def test_clock_jump_is_retained_as_an_integrity_issue(self):
        frames = regular_frames()
        for f in frames[10:]:
            f["collected_at_epoch_s"] += 30
        result = analyze(frames)
        self.assertFalse(result["comparison_eligible"])
        self.assertGreater(result["clock_max_wall_minus_monotonic_abs_s"], 29)

    def test_restart_and_ready_flap_remain_experimental_outcomes(self):
        frames = regular_frames()
        pod = next(p for p in frames[8]["resources"]["items"]
                   if p.get("kind") == "Pod" and p["metadata"]["name"] == "v2-pod-0")
        pod["status"]["containerStatuses"][0]["restartCount"] = 1
        pod["status"]["containerStatuses"][0]["ready"] = False
        pod["status"]["conditions"][0]["status"] = "False"
        result = analyze(frames)
        self.assertTrue(result["comparison_eligible"])
        self.assertFalse(result["functional_success"])
        self.assertEqual(result["update_time_s"], 2.5)
        self.assertEqual(result["stable_completion_streak_started_after_update_s"], 8.5)

    def test_stale_deployment_generation_cannot_count_as_completion(self):
        frames = regular_frames()
        for f in frames[1:]:
            rolling.one(f["resources"], "Deployment",
                        "sentiment-api")["status"]["observedGeneration"] = 10
        result = analyze(frames)
        self.assertTrue(result["comparison_eligible"])
        self.assertIsNone(result["update_time_s"])
        self.assertTrue(result["update_time_right_censored"])

    def test_rollout_timeout_is_censored_and_kept(self):
        frames = regular_frames()
        for f in frames[1:]:
            rolling.one(f["resources"], "Deployment",
                        "sentiment-api")["status"]["availableReplicas"] = 0
        result = analyze(frames)
        self.assertTrue(result["comparison_eligible"])
        self.assertIsNone(result["update_time_s"])
        self.assertTrue(result["update_time_right_censored"])
        self.assertEqual(result["censor_after_s"], 19.6)

    def test_completion_after_limit_does_not_retroactively_pass(self):
        result = analyze(update_limit=2)
        self.assertTrue(result["comparison_eligible"])
        self.assertIsNone(result["update_time_s"])
        self.assertTrue(result["update_time_right_censored"])

    def test_unrelated_pod_cannot_impersonate_a_backend(self):
        frames = regular_frames()
        pod = next(p for p in frames[7]["resources"]["items"]
                   if p.get("kind") == "Pod" and p["metadata"]["name"] == "v2-pod-0")
        pod["metadata"]["ownerReferences"][0]["uid"] = "unrelated-rs"
        self.assertFalse(analyze(frames)["comparison_eligible"])

    def test_runtime_image_ids_are_resolved_independently_of_docker_ids(self):
        def resolve(recorder, version, reference, expected, name):
            return {"version": version, "verified": True,
                    "config_digest": expected["node_id"]}
        with patch.object(rolling, "attest_image", side_effect=resolve):
            records, issues = rolling.attest_runtime_images(
                object(), regular_frames(),
                {"v1": {"node_id": "node-v1"}, "v2": {"node_id": "node-v2"}})
        self.assertFalse(issues)
        self.assertEqual(len(records), 2)

    def test_runtime_image_resolution_problem_is_not_silently_accepted(self):
        with patch.object(rolling, "attest_image",
                          side_effect=RuntimeError("wrong image content")):
            _, issues = rolling.attest_runtime_images(
                object(), regular_frames(),
                {"v1": {"node_id": "node-v1"}, "v2": {"node_id": "node-v2"}})
        self.assertEqual(len(issues), 2)


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        self.server.payload = json.loads(self.rfile.read(
            int(self.headers["Content-Length"])))
        body = json.dumps(self.server.body).encode()
        self.send_response(self.server.status_code)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Pod-Name", self.server.backend)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class ProbeTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.body = probe(1, "v2")["response_json"]
        self.server.backend = "v2-pod-0"
        self.server.status_code = 200
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": .01}, daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def test_real_http_probe_keeps_payload_and_version_evidence(self):
        raw = rolling.raw_probe(WORKLOAD, port=self.server.server_port)
        evaluated = rolling.evaluate_probe(raw, WORKLOAD, {"v2-pod-0": "v2"})
        self.assertTrue(evaluated["success"], evaluated["error"])
        self.assertEqual(self.server.payload, {"text": "fixed text fixed text "})
        self.assertEqual(raw["response_json"]["app_version"], "v2")

    def test_http_failure_and_response_body_are_retained(self):
        self.server.status_code = 503
        raw = rolling.raw_probe(WORKLOAD, port=self.server.server_port)
        evaluated = rolling.evaluate_probe(raw, WORKLOAD, {"v2-pod-0": "v2"})
        self.assertFalse(evaluated["success"])
        self.assertEqual(evaluated["status_code"], 503)
        self.assertIn("app_version", evaluated["response_excerpt"])

    def test_non_finite_response_is_a_serializable_failed_probe(self):
        for value in (float("nan"), float("inf")):
            with self.subTest(value=value):
                self.server.body["score"] = value
                raw = rolling.raw_probe(WORKLOAD, port=self.server.server_port)
                json.dumps(raw, allow_nan=False)
                evaluated = rolling.evaluate_probe(
                    raw, WORKLOAD, {"v2-pod-0": "v2"})
                self.assertFalse(evaluated["success"])
                self.assertTrue(raw["transport_error"])
                self.assertIn("score", raw["response_excerpt"])


class FakeRecorder:
    calls = []

    def __init__(self, directory, manifest):
        self.directory, self.manifest = directory, manifest

    def save(self, **values):
        self.manifest.update(values)
        rolling.atomic_json(self.directory / "manifest.json", self.manifest)

    def capture(self, args, name, timeout=30):
        self.calls.append((args, name))
        if args[:2] == ["git", "rev-parse"]:
            return "source-commit\n"
        if args[:2] == ["docker", "inspect"]:
            return json.dumps([{"HostConfig": {"NanoCpus": 6000000000,
                                              "Memory": 6*1024**3, "MemorySwap": 6*1024**3}}])
        return "{}"

    def stop_child(self):
        pass


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)
        self.source = self.root / "scripts/run_rolling_update.py"
        self.source.parent.mkdir()
        self.source.write_text("frozen implementation")
        registry = self.root / "results/analysis/load_comparison/run_registry.json"
        registry.parent.mkdir(parents=True)
        registry.write_text("{}")
        self.stack = ExitStack()
        self.stack.enter_context(patch.object(rolling, "ROOT", self.root))
        self.stack.enter_context(patch.object(
            rolling, "STUDY", self.root / "results/experiments/rolling_update"))
        self.stack.enter_context(patch.object(
            rolling, "SOURCES", ["scripts/run_rolling_update.py"]))
        self.stack.enter_context(patch.object(rolling, "frozen_reference",
                                             return_value=({}, {})))
        self.stack.enter_context(patch.object(rolling, "Recorder", FakeRecorder))
        self.stack.enter_context(patch.object(
            rolling, "inspect_images", return_value={"v1": {"id": "one"},
                                                      "v2": {"id": "two"}}))
        self.stack.enter_context(patch.object(
            rolling, "attest_runtime_images", return_value=([], [])))
        self.prepare = self.stack.enter_context(patch.object(
            rolling, "prepare", side_effect=self.fake_prepare))
        self.observe = self.stack.enter_context(patch.object(
            rolling, "observe", side_effect=self.fake_observe))
        workload = self.root / "load/workload.json"
        workload.parent.mkdir()
        workload.write_text(json.dumps(WORKLOAD))
        FakeRecorder.calls = []

    def tearDown(self):
        self.stack.close()
        self.temporary.cleanup()

    def fake_prepare(self, recorder):
        recorder.save(initial_deployment=DEPLOYMENT, initial_service=SERVICE,
                      baseline_passed=True, baseline_dir="baseline-record")
        return INITIAL, DEPLOYMENT, SERVICE, TARGET

    def fake_observe(self, recorder, *args):
        # Deliberately retain a service failure in an otherwise eligible run.
        result = analyze(rows=[probe(.1), {**probe(3, "v2"), "status_code": 502}])
        for name in ("resource_observations.jsonl", "probe_requests.jsonl",
                     "evaluated_probes.jsonl", "update.json", "update_to_v2_patch.json"):
            (recorder.directory / name).write_text("{}\n")
        return result, regular_frames()

    def run_main(self, *arguments):
        with patch.object(sys, "argv", ["run_rolling_update.py", *arguments]), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            return rolling.main()

    def test_explicit_pilot_or_main_role_is_required(self):
        with self.assertRaises(SystemExit):
            self.run_main("--repetition", "1")
        self.prepare.assert_not_called()
        self.assertFalse(FakeRecorder.calls)

    def test_pilot_does_not_consume_or_freeze_main_slots(self):
        self.assertEqual(self.run_main("--pilot", "--repetition", "1"), 0)
        self.assertEqual(rolling.accepted_records(), {})
        self.source.write_text("revised after pilot")
        self.assertEqual(self.run_main("--main", "--repetition", "1"), 0)
        self.assertEqual(set(rolling.accepted_records()), {"U1"})
        pilot = next((rolling.STUDY / "pilots").glob("*/manifest.json"))
        self.assertFalse(rolling.read(pilot)["included_in_main_comparison"])

    def test_repeated_command_reads_record_without_another_update(self):
        self.run_main("--pilot", "--repetition", "1")
        self.prepare.reset_mock()
        self.observe.reset_mock()
        FakeRecorder.calls.clear()
        self.assertEqual(self.run_main("--pilot", "--repetition", "1"), 0)
        self.prepare.assert_not_called()
        self.observe.assert_not_called()
        self.assertFalse(FakeRecorder.calls)

    def test_wrong_main_order_is_rejected_before_preparation(self):
        with self.assertRaisesRegex(RuntimeError, "U1"):
            self.run_main("--main", "--repetition", "2")
        self.prepare.assert_not_called()
        self.assertFalse(FakeRecorder.calls)

    def test_service_failure_is_retained_and_not_replaced_by_another_attempt(self):
        self.run_main("--main", "--repetition", "1")
        path, record = rolling.accepted_records()["U1"]
        self.assertFalse(record["result"]["functional_success"])
        self.assertTrue(record["comparison_eligible"])
        self.prepare.reset_mock()
        with self.assertRaisesRegex(RuntimeError, "U2"):
            self.run_main("--main", "--repetition", "1",
                          "--attempt", "2", "--reason", "try to get fewer errors")
        self.prepare.assert_not_called()

    def test_changed_frozen_source_is_rejected_before_preparation(self):
        self.run_main("--main", "--repetition", "1")
        self.prepare.reset_mock()
        FakeRecorder.calls.clear()
        self.source.write_text("changed after main")
        with self.assertRaisesRegex(RuntimeError, "sources/protocol changed"):
            self.run_main("--main", "--repetition", "2")
        self.prepare.assert_not_called()
        self.assertFalse(FakeRecorder.calls)

    def test_changed_summary_cannot_be_selected(self):
        self.run_main("--main", "--repetition", "1")
        path, _ = rolling.accepted_records()["U1"]
        (path.parent / "summary.json").write_text("{}")
        with self.assertRaisesRegex(RuntimeError, "summary changed"):
            rolling.accepted_records()

    def test_additional_attempt_requires_reason(self):
        with self.assertRaises(SystemExit):
            self.run_main("--pilot", "--repetition", "1", "--attempt", "2")
        self.prepare.assert_not_called()

    def test_failed_preparation_never_starts_the_observation_or_update(self):
        self.prepare.side_effect = RuntimeError("Baseline did not pass")
        self.assertEqual(self.run_main("--pilot", "--repetition", "1"), 1)
        self.observe.assert_not_called()
        record = rolling.read(next((rolling.STUDY / "pilots").glob("*/manifest.json")))
        self.assertEqual(record["phase"], "failed")
        self.assertIn("Baseline did not pass", record["error"])


class ObservationTests(unittest.TestCase):
    def test_short_threaded_observation_updates_once_and_keeps_durable_requests(self):
        changed = {"value": False}
        with tempfile.TemporaryDirectory() as temporary:
            recorder = FakeRecorder(Path(temporary), {})
            rolling.atomic_json(
                recorder.directory / "update_to_v2_patch.json",
                rolling.patch_document(DEPLOYMENT, TARGET["template"]))
            def capture(args, name, timeout=30):
                if name == "immediately_before_update":
                    return json.dumps(resources())
                if name == "update_patch":
                    self.assertFalse(changed["value"])
                    changed["value"] = True
                    return json.dumps(rolling.one(resources("v2"),
                                                  "Deployment", "sentiment-api"))
                raise AssertionError(name)
            recorder.capture = capture
            def collect(*args, **kwargs):
                return type("Response", (), {
                    "returncode": 0, "stderr": "",
                    "stdout": json.dumps(resources("v2" if changed["value"] else "v1"))
                })()
            def send(workload):
                row = probe(time.perf_counter(), "v2" if changed["value"] else "v1")
                row["finished_at_perf_counter_s"] = time.perf_counter()
                return row
            with patch.object(rolling.subprocess, "run", side_effect=collect), \
                    patch.object(rolling, "raw_probe", side_effect=send), \
                    redirect_stdout(io.StringIO()):
                result, _ = rolling.observe(
                    recorder, INITIAL, DEPLOYMENT, SERVICE, TARGET, WORKLOAD,
                    seconds=.30, update_at=.10, period=.02, update_limit=.18, hold=.03)
            self.assertTrue(changed["value"])
            self.assertTrue(result["comparison_eligible"], result["measurement_issues"])
            self.assertGreater(result["all_probes"]["requests"], 3)
            self.assertEqual(result["all_probes"]["errors"], 0)
            raw_rows = (Path(temporary) / "probe_requests.jsonl").read_text().splitlines()
            self.assertEqual(len(raw_rows), result["all_probes"]["requests"])
            self.assertTrue((Path(temporary) / "update.json").is_file())

    def test_failed_pre_update_identity_check_never_requests_the_patch(self):
        with tempfile.TemporaryDirectory() as temporary:
            recorder = FakeRecorder(Path(temporary), {})
            live = resources()
            pod = next(x for x in live["items"]
                       if x.get("kind") == "Pod"
                       and x["metadata"]["name"] == "v1-pod-0")
            pod["status"]["containerStatuses"][0]["containerID"] = "changed"
            calls = []
            def capture(args, name, timeout=30):
                calls.append(name)
                return json.dumps(live)
            recorder.capture = capture
            def collect(*args, **kwargs):
                return type("Response", (), {
                    "returncode": 0, "stderr": "",
                    "stdout": json.dumps(resources())
                })()
            def send(workload):
                row = probe(time.perf_counter())
                row["finished_at_perf_counter_s"] = time.perf_counter()
                return row
            with patch.object(rolling.subprocess, "run", side_effect=collect), \
                    patch.object(rolling, "raw_probe", side_effect=send), \
                    redirect_stdout(io.StringIO()):
                result, _ = rolling.observe(
                    recorder, INITIAL, DEPLOYMENT, SERVICE, TARGET, WORKLOAD,
                    seconds=.30, update_at=.08, period=.02, update_limit=.18, hold=.03)
            self.assertNotIn("update_patch", calls)
            self.assertFalse(result["update"]["attempted"])
            self.assertFalse(result["comparison_eligible"])


class PreparationTests(unittest.TestCase):
    def test_v1_reset_happens_at_zero_before_three_pods_and_baseline(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "execution"
            directory.mkdir()
            reference = {"immutable_reference": True}
            reference_path = root / "results/preliminary/experiment_reference.json"
            reference_path.parent.mkdir(parents=True)
            rolling.atomic_json(reference_path, reference)
            calls = []

            class PreparationRecorder(FakeRecorder):
                def capture(self, args, name, timeout=30):
                    calls.append((name, args))
                    if name == "resources_before":
                        return json.dumps(resources("v2"))
                    if name == "zero_deployment":
                        deployment = rolling.one(resources("v2"), "Deployment",
                                                 "sentiment-api")
                        deployment["spec"]["replicas"] = 0
                        return json.dumps(deployment)
                    if name == "reset_to_v1":
                        document = rolling.read(directory / "reset_to_v1_patch.json")
                        self_outer.assertEqual(document[1]["value"]["replicas"], 0)
                        self_outer.assertEqual(document[2]["value"], TEMPLATE)
                    if name == "metric_pods_00":
                        return json.dumps({"items": [api_pod(i) for i in range(3)]})
                    if name == "metrics_00":
                        return json.dumps({"items": [{"metadata": {
                            "name": f"v1-pod-{i}"}} for i in range(3)]})
                    if name == "resources_after_baseline":
                        return json.dumps(resources())
                    if name == "server_dry_run":
                        self_outer.assertIn("--dry-run=server", args)
                        return json.dumps(rolling.one(resources("v2"), "Deployment",
                                                      "sentiment-api"))
                    return "{}"

                def stream_child(self, args, phase, expected_parent):
                    calls.append(("baseline", args))
                    self_outer.assertEqual(args[-2:], ["--case", "B"])
                    baseline = expected_parent / "test-baseline"
                    baseline.mkdir(parents=True)
                    rolling.atomic_json(baseline / "summary.json", {
                        "baseline_passed": True, "case": "B",
                        "initial_identities": INITIAL,
                    })
                    rolling.atomic_json(baseline / "reference_used.json", reference)
                    self.save(baseline_dir=str(baseline.relative_to(root)))
                    return 0

            self_outer = self
            recorder = PreparationRecorder(directory, {})
            with patch.object(rolling, "ROOT", root), redirect_stdout(io.StringIO()):
                initial, deployment, service, target = rolling.prepare(recorder)
            names = [name for name, _ in calls]
            self.assertLess(names.index("scale_to_zero"), names.index("reset_to_v1"))
            self.assertLess(names.index("reset_to_v1"), names.index("scale_to_three"))
            self.assertLess(names.index("scale_to_three"), names.index("baseline"))
            self.assertLess(names.index("baseline"), names.index("server_dry_run"))
            self.assertNotIn("update_patch", names)
            self.assertTrue(recorder.manifest["baseline_passed"])
            self.assertEqual(target["replicas"], 3)
            self.assertEqual(initial, INITIAL)
            self.assertEqual(rolling.read(reference_path), reference)


if __name__ == "__main__":
    unittest.main()
