"""Offline tests: no Kubernetes, Docker or model execution."""

import copy
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
from pathlib import Path
from contextlib import ExitStack, redirect_stderr, redirect_stdout
import io
import sys
import tempfile
import threading
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import run_container_recovery as recovery


OLD = "containerd://" + "a" * 64
NEW = "containerd://" + "b" * 64
IMAGE = "image@sha256:fixed"
ORIGINAL = {"uid": "uid-api", "container_id": OLD, "image_id": IMAGE}
WORKLOAD = {
    "text_unit": "fixed text ", "repetitions": 2, "expected_label": "POSITIVE",
    "app_version": "v1", "model_revision": "model-revision",
}
PREDICTION = {"label": "POSITIVE", "score": .99,
              "app_version": "v1", "model_revision": "model-revision"}
DEPLOYMENT = {
    "kind": "Deployment", "metadata": {"name": "sentiment-api", "uid": "dep-uid"},
    "spec": {"replicas": 1, "template": {"spec": {"restartPolicy": "Always"}}},
}


def pod(container_id=OLD, ready=True, restarts=0, uid="uid-api", image=IMAGE,
        name="api-one"):
    return {
        "metadata": {"name": name, "uid": uid,
                     "labels": {"app.kubernetes.io/name": "sentiment-api"}},
        "status": {"phase": "Running",
                   "conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                   "containerStatuses": [{
                       "name": "api", "containerID": container_id, "imageID": image,
                       "restartCount": restarts, "ready": ready,
                       "state": {"running": {}},
                   }]},
    }


def nginx():
    return {
        "metadata": {"name": "nginx", "uid": "uid-nginx",
                     "labels": {"app": "nginx-proxy"}},
        "status": {"phase": "Running", "conditions": [
            {"type": "Ready", "status": "True"}], "containerStatuses": [{
                "name": "nginx-unprivileged", "ready": True,
                "containerID": "nginx-container", "imageID": "nginx-image",
            }]},
    }


def frame(stamp, **options):
    return {"finished_perf_counter_s": stamp, "pods": {"items": [pod(**options)]}}


class Handler(BaseHTTPRequestHandler):
    def do_POST(self):
        request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append(request)
        failing = (self.server.stopped_at is not None
                   and time.perf_counter() - self.server.stopped_at < .15)
        status = 502 if failing else self.server.response_status
        body = json.dumps(self.server.prediction).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("X-Pod-Name", self.server.pod_name)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.response_status = 200
        self.server.prediction = copy.deepcopy(PREDICTION)
        self.server.pod_name = "api-one"
        self.server.seen = []
        self.server.stopped_at = None
        self.thread = threading.Thread(
            target=self.server.serve_forever, kwargs={"poll_interval": .01},
            daemon=True)
        self.thread.start()

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=1)

    def result(self, frames, deadline=140, hold=10):
        return recovery.recovery(
            frames, 100, deadline, "api-one", ORIGINAL, hold)

    def test_old_ready_container_is_not_recovery(self):
        result = self.result([frame(t, restarts=1) for t in (101, 106, 111)])
        self.assertFalse(result["target_container_recovered"])

    def test_new_container_requires_full_ready_hold(self):
        frames = [frame(t, container_id=NEW, restarts=1) for t in (101, 106, 111)]
        result = self.result(frames)
        self.assertEqual(result["recovery_time_s"], 1)
        self.assertEqual(result["stable_recovery_confirmed_after_stop_s"], 11)

    def test_ready_flap_restarts_stability_streak(self):
        frames = [frame(101, container_id=NEW, restarts=1),
                  frame(106, container_id=NEW, restarts=1, ready=False)]
        frames += [frame(t, container_id=NEW, restarts=1) for t in (111, 116, 121)]
        result = self.result(frames)
        self.assertEqual(result["first_observed_new_container_ready_after_stop_s"], 1)
        self.assertEqual(result["recovery_time_s"], 11)

    def test_large_observation_gap_cannot_bridge_ready_hold(self):
        frames = [frame(t, container_id=NEW, restarts=1) for t in (101, 108, 113, 118)]
        self.assertEqual(self.result(frames)["recovery_time_s"], 8)

    def test_replaced_pod_is_not_same_pod_recovery(self):
        frames = [frame(t, container_id=NEW, restarts=1, uid="new-uid")
                  for t in (101, 106, 111)]
        result = self.result(frames)
        self.assertFalse(result["target_container_recovered"])
        self.assertTrue(result["target_pod_replaced"])

    def test_changed_image_or_missing_restart_cannot_pass(self):
        for options in ({"image": "wrong-image", "restarts": 1}, {"restarts": 0}):
            with self.subTest(options=options):
                frames = [frame(t, container_id=NEW, **options) for t in (101, 106, 111)]
                self.assertFalse(self.result(frames)["target_container_recovered"])

    def test_hold_after_deadline_is_censored(self):
        frames = [frame(t, container_id=NEW, restarts=1) for t in (101, 106, 111)]
        result = self.result(frames, deadline=110)
        self.assertFalse(result["target_container_recovered"])
        self.assertEqual(result["first_observed_new_container_ready_after_stop_s"], 1)

    def test_probe_checks_payload_and_success(self):
        row = recovery.probe("127.0.0.1", self.server.server_port, WORKLOAD, {"api-one"})
        self.assertTrue(row["success"])
        self.assertEqual(self.server.seen, [{"text": "fixed text fixed text "}])
        self.assertEqual(row["validated_response"], PREDICTION)

    def test_bad_status_backend_prediction_and_score_are_retained(self):
        options = [
            ("response_status", 502), ("pod_name", "other-pod"),
            ("prediction", {**PREDICTION, "label": "NEGATIVE"}),
            ("prediction", {**PREDICTION, "model_revision": "other-model"}),
            ("prediction", {**PREDICTION, "score": True}),
        ]
        for attribute, value in options:
            previous = getattr(self.server, attribute)
            setattr(self.server, attribute, value)
            row = recovery.probe("127.0.0.1", self.server.server_port, WORKLOAD, {"api-one"})
            self.assertFalse(row["success"])
            self.assertIsNotNone(row["error"])
            self.assertGreaterEqual(row["response_time_ms"], 0)
            setattr(self.server, attribute, previous)

    def test_changed_controls_are_rejected(self):
        wrong = copy.deepcopy(DEPLOYMENT)
        wrong["spec"]["replicas"] = 3
        with self.assertRaisesRegex(RuntimeError, "desired replicas"):
            recovery.check_controls({"items": [wrong]}, DEPLOYMENT, 1)
        hpa = {"kind": "HorizontalPodAutoscaler",
               "spec": {"scaleTargetRef": {"name": "sentiment-api"}}}
        with self.assertRaisesRegex(RuntimeError, "HPA"):
            recovery.check_controls({"items": [DEPLOYMENT, hpa]}, DEPLOYMENT, 1)

    def test_failed_probe_is_counted_but_not_in_success_latency(self):
        result = recovery.request_summary([
            {"success": True, "response_time_ms": 100},
            {"success": True, "response_time_ms": 300},
            {"success": False, "response_time_ms": 10000},
        ])
        self.assertEqual(result["requests"], 3)
        self.assertEqual(result["errors"], 1)
        self.assertEqual(result["successful_latency_ms"]["n"], 2)
        self.assertEqual(result["successful_latency_ms"]["mean"], 200)
        self.assertEqual(result["successful_latency_ms"]["p95_linear"], 290)

    def test_repeated_command_does_not_prepare_or_stop_again(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            directory = root / "R1-1-attempt-1"
            directory.mkdir()
            (directory / "manifest.json").write_text(json.dumps({
                "label": "R1-1", "attempt": 1, "execution_complete": True,
                "mode": "main",
            }))
            with patch.object(recovery, "STUDY", root), patch.object(
                sys, "argv", ["run_container_recovery.py",
                              "--main", "--replicas", "1", "--repetition", "1"]
            ), patch.object(recovery, "prepare") as prepare, redirect_stdout(io.StringIO()):
                self.assertEqual(recovery.main(), 0)
                prepare.assert_not_called()

    def test_eligible_service_failure_is_not_replaced_by_faster_attempt(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for attempt, eligible in ((1, True), (2, True), (3, False)):
                directory = root / f"R1-1-attempt-{attempt}"
                directory.mkdir()
                (directory / "manifest.json").write_text(json.dumps({
                    "attempt": attempt, "execution_complete": True,
                    "mode": "main", "included_in_main_comparison": True,
                    "comparison_eligible": eligible,
                    "result": {"all_probes": {"errors": 8 if attempt == 1 else 0}},
                }))
            with patch.object(recovery, "STUDY", root):
                accepted = recovery.accepted_records()
            self.assertEqual(accepted["R1-1"][1]["attempt"], 1)
            self.assertEqual(accepted["R1-1"][1]["result"]["all_probes"]["errors"], 8)

    def test_non_target_change_fields_and_deduplication(self):
        initial = {"api": {
            "api-one": ORIGINAL,
            "api-two": {"uid": "uid-two", "container_id": "containerd://"+"c"*64,
                        "image_id": IMAGE},
        }}
        variants = [
            ({"container_id": "containerd://"+"d"*64}, "container_id_changed"),
            ({"image": "changed-image"}, "image_id_changed"),
            ({"restarts": 1}, "restart_count_changed_or_unavailable"),
            ({"ready": False}, "readiness_lost"),
        ]
        for change, reason in variants:
            other = pod(name="api-two", uid="uid-two",
                        container_id="containerd://"+"c"*64)
            key = {"container_id": "containerID", "image": "imageID",
                   "restarts": "restartCount", "ready": "ready"}[next(iter(change))]
            other["status"]["containerStatuses"][0][key] = next(iter(change.values()))
            observations = [
                {"finished_perf_counter_s": t,
                 "pods": {"items": [pod(NEW, restarts=1), other]}}
                for t in (101, 106)
            ]
            events = recovery.non_target_events(observations, initial, "api-one", 120, 100)
            self.assertEqual(len(events), 1)
            self.assertIn(reason, events[0]["reasons"])
            self.assertEqual(events[0]["observations"], 2)
            self.assertEqual(events[0]["first_observed_perf_counter_s"], 101)
            self.assertEqual(events[0]["last_observed_perf_counter_s"], 106)
            self.assertTrue(events[0]["first_seen_after_stop"])

    def test_target_restart_is_not_a_non_target_event(self):
        other = pod(name="api-two", uid="uid-two",
                    container_id="containerd://"+"c"*64)
        initial = {"api": {
            "api-one": ORIGINAL,
            "api-two": {"uid": "uid-two", "container_id": "containerd://"+"c"*64,
                        "image_id": IMAGE},
        }}
        observations = [{"finished_perf_counter_s": 101,
                         "pods": {"items": [pod(NEW, restarts=1), other]}}]
        self.assertEqual(
            recovery.non_target_events(observations, initial, "api-one", 120, 100), [])

    def test_missing_observation_does_not_invent_other_container_failure(self):
        initial = {"api": {
            "api-one": ORIGINAL,
            "api-two": {"uid": "uid-two", "container_id": "containerd://"+"c"*64,
                        "image_id": IMAGE},
        }}
        unavailable = [{"finished_perf_counter_s": 101, "issue": "API unavailable"}]
        self.assertEqual(
            recovery.non_target_events(unavailable, initial, "api-one", 120, 100), [])
        missing_status = pod(name="api-two", uid="uid-two")
        missing_status["status"]["containerStatuses"] = []
        events = recovery.non_target_events([{
            "finished_perf_counter_s": 101,
            "pods": {"items": [pod(), missing_status]},
        }], initial, "api-one", 120, 100)
        self.assertIn("container_id_unavailable", events[0]["reasons"])
        self.assertIsNone(events[0]["observed"]["restart_count"])

    def test_explicit_role_is_required_before_any_preparation(self):
        with patch.object(sys, "argv", [
            "run_container_recovery.py", "--replicas", "1", "--repetition", "1",
        ]), patch.object(recovery, "prepare") as prepare, redirect_stderr(io.StringIO()):
            with self.assertRaises(SystemExit) as caught:
                recovery.main()
            self.assertEqual(caught.exception.code, 2)
            prepare.assert_not_called()

    def test_pilot_records_are_never_accepted_even_in_main_shaped_directory(self):
        with tempfile.TemporaryDirectory() as temporary:
            root = Path(temporary)
            for parent in (root, root / "pilots"):
                directory = parent / "R1-1-attempt-1"
                directory.mkdir(parents=True)
                (directory / "manifest.json").write_text(json.dumps({
                    "attempt": 1, "mode": "pilot", "execution_complete": True,
                    "comparison_eligible": True, "included_in_main_comparison": False,
                }))
            with patch.object(recovery, "STUDY", root):
                self.assertEqual(recovery.accepted_records(), {})

    def test_pilot_does_not_freeze_sources_or_consume_first_main_slot(self):
        class FakeRecorder:
            def __init__(self, directory, manifest):
                self.directory = directory
                self.manifest = manifest

            def save(self, **values):
                self.manifest.update(values)
                recovery.atomic_json(self.directory / "manifest.json", self.manifest)

            def capture(self, args, name, timeout=30):
                return "test-version" if name == "crictl_version" else "{}"

            def stop_child(self):
                pass

        def fake_observe(recorder, *args, **kwargs):
            recorder.save(target_pod="api-one")
            return {"execution_complete": True, "comparison_eligible": True,
                    "isolated_stop_comparison_eligible": True}

        with tempfile.TemporaryDirectory() as temporary, ExitStack() as stack:
            root = Path(temporary)
            registry = root / "results/analysis/load_comparison/run_registry.json"
            registry.parent.mkdir(parents=True)
            registry.write_text("{}")
            (root / "load").mkdir()
            (root / "load/workload.json").write_text(json.dumps(WORKLOAD))
            marker = root / "marker"
            marker.write_text("pilot-source")
            study = root / "results/experiments/container_recovery"
            stack.enter_context(patch.object(recovery, "ROOT", root))
            stack.enter_context(patch.object(recovery, "STUDY", study))
            stack.enter_context(patch.object(recovery, "SOURCES", ["marker"]))
            stack.enter_context(patch.object(recovery, "Recorder", FakeRecorder))
            stack.enter_context(patch.object(recovery, "frozen_reference", return_value=({}, {})))
            stack.enter_context(patch.object(recovery, "prepare", return_value=({}, DEPLOYMENT)))
            stack.enter_context(patch.object(recovery, "observe", side_effect=fake_observe))
            with patch.object(sys, "argv", [
                "run_container_recovery.py", "--pilot", "--replicas", "1", "--repetition", "1",
            ]), redirect_stdout(io.StringIO()):
                self.assertEqual(recovery.main(), 0)
            pilot = recovery.read(study / "pilots/P-R1-1-attempt-1/manifest.json")
            self.assertEqual(pilot["mode"], "pilot")
            self.assertFalse(pilot["included_in_main_comparison"])
            self.assertEqual(recovery.accepted_records(), {})
            marker.write_text("main-source-after-pilot")
            with patch.object(sys, "argv", [
                "run_container_recovery.py", "--main", "--replicas", "1", "--repetition", "1",
            ]), redirect_stdout(io.StringIO()):
                self.assertEqual(recovery.main(), 0)
            main = recovery.read(study / "R1-1-attempt-1/manifest.json")
            self.assertEqual(main["mode"], "main")
            self.assertTrue(main["included_in_main_comparison"])
            self.assertNotEqual(main["source_hashes"], pilot["source_hashes"])
            self.assertEqual(set(recovery.accepted_records()), {"R1-1"})

    def _observe_fixture(self, with_secondary_restart=False):
        server = self.server
        commands = []
        count = 3 if with_secondary_restart else 1
        original_pods = [pod()]
        if count == 3:
            original_pods += [
                pod(name="api-two", uid="uid-two", container_id="containerd://"+"c"*64),
                pod(name="api-three", uid="uid-three", container_id="containerd://"+"e"*64),
            ]
        deployment = copy.deepcopy(DEPLOYMENT)
        deployment["spec"]["replicas"] = count

        def current_pods():
            stopped = server.stopped_at is not None
            ready = not stopped or time.perf_counter() - server.stopped_at >= .04
            items = [
                pod(container_id=NEW if stopped else OLD, ready=ready,
                    restarts=1 if stopped else 0),
                nginx(),
            ]
            if count == 3:
                items += [
                    pod(name="api-two", uid="uid-two",
                        container_id="containerd://"+("d" if stopped else "c")*64,
                        restarts=1 if stopped else 0),
                    copy.deepcopy(original_pods[2]),
                ]
            return {"items": items}

        class FakeRecorder:
            def __init__(self, directory):
                self.directory = directory
                self.manifest = {}

            def save(self, **values):
                self.manifest.update(values)

            def capture(self, args, name, timeout=30):
                commands.append(args)
                if name == "fault_pods_before":
                    return json.dumps({"items": original_pods})
                if name == "fault_runtime_before":
                    return json.dumps({"status": {
                        "id": "a" * 64, "state": "CONTAINER_RUNNING"}})
                if name == "fault_stop":
                    server.stopped_at = time.perf_counter()
                    return "a" * 64
                if name.startswith("controls_"):
                    return json.dumps({"items": [deployment]})
                raise AssertionError(name)

        def fake_run(args, **kwargs):
            return SimpleNamespace(returncode=0, stderr="", stdout=json.dumps(current_pods()))

        with tempfile.TemporaryDirectory() as temporary:
            directory = Path(temporary)
            recorder = FakeRecorder(directory)
            initial = {"api": {
                p["metadata"]["name"]: {
                    "uid": p["metadata"]["uid"],
                    "container_id": recovery.status(p)["containerID"],
                    "image_id": recovery.status(p)["imageID"],
                } for p in original_pods},
                       "nginx": recovery.nginx_identity({"items": [nginx()]})}
            with patch.object(recovery.subprocess, "run", side_effect=fake_run), \
                    redirect_stdout(io.StringIO()):
                result = recovery.observe(
                    recorder, count, initial, deployment, WORKLOAD,
                    seconds=1.2, fault_at=.25, period=.03, hold=.1,
                    port=server.server_port)
            self.assertTrue(result["comparison_eligible"], result)
            self.assertTrue(result["target_container_recovered"])
            self.assertGreater(result["all_probes"]["errors"], 0)
            self.assertEqual(result["all_probes"]["requests"],
                             sum(p["requests"] for p in result["probe_phases"].values()))
            self.assertEqual(result["probe_accounting"]["attempts_started"],
                             result["probe_accounting"]["attempts_recorded"])
            self.assertTrue((directory / "probe_requests.jsonl").is_file())
            self.assertTrue((directory / "pod_observations.jsonl").is_file())
            fault = json.loads((directory / "fault.json").read_text())
            self.assertEqual(fault["command"][-4:], ["stop", "--timeout", "1", "a"*64])
            self.assertNotIn("--all", fault["command"])
            return result

    def test_stop_observation_keeps_failures_and_exact_identity(self):
        result = self._observe_fixture()
        self.assertTrue(result["isolated_stop_comparison_eligible"])
        self.assertEqual(result["non_target_container_events"], [])

    def test_secondary_restart_is_recorded_without_erasing_service_outcome(self):
        result = self._observe_fixture(with_secondary_restart=True)
        self.assertTrue(result["comparison_eligible"])
        self.assertTrue(result["request_measurements_valid"])
        self.assertFalse(result["isolated_stop_comparison_eligible"])
        self.assertGreater(result["all_probes"]["errors"], 0)
        self.assertEqual(
            {event["pod_name"] for event in result["non_target_container_events"]},
            {"api-two"})


if __name__ == "__main__":
    unittest.main()
