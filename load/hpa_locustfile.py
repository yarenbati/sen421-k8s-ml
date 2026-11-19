"""Dynamic-backend workload for scripts/run_hpa_pilot.py only."""

import json
import math
import os
import re
import time
from pathlib import Path

import gevent
from locust import HttpUser, constant, events, task

WORKLOAD = json.loads(Path(__file__).with_name("workload.json").read_text())
PAYLOAD = {"text": WORKLOAD["text_unit"] * WORKLOAD["repetitions"]}
POD_PATTERN = re.compile(re.escape(os.environ["SEN421_HPA_POD_PREFIX"]) + r"[a-z0-9]+\Z")
OUTPUT_DIR = Path(os.environ["SEN421_HPA_OUTPUT"])
_requests_file = None
_started = None
_cpu_started = None
_started_epoch = None
_timer = None
_stop_requested_elapsed = None
_stopping_elapsed = None
_stopping_epoch = None
_attempts_started = 0
_attempts_recorded = 0
_pending_attempts = {}


@events.init_command_line_parser.add_listener
def add_pilot_duration(parser):
    parser.add_argument("--pilot-duration", type=int, default=None,
                        help="Active pilot seconds from test_start, followed by request drain")


def stop_at_deadline(environment, duration):
    global _stop_requested_elapsed
    deadline = _started + duration
    while True:
        remaining = deadline - time.perf_counter()
        if remaining <= 0:
            break
        # Recheck a monotonic deadline, including after an early timer wake-up.
        gevent.sleep(min(remaining, 1.0))
    _stop_requested_elapsed = time.perf_counter() - _started
    environment.runner.quit()


@events.test_start.add_listener
def start_recording(environment, **kwargs):
    global _requests_file, _started, _cpu_started, _started_epoch, _timer
    global _attempts_started, _attempts_recorded
    _attempts_started = _attempts_recorded = 0
    _pending_attempts.clear()
    duration = environment.parsed_options.pilot_duration
    if duration is None or duration <= 0 or environment.parsed_options.run_time:
        raise ValueError("Use --pilot-duration with native --run-time 0 for this controller")
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _requests_file = (OUTPUT_DIR / "requests.jsonl").open("w", buffering=1)
    _started = time.perf_counter()
    _cpu_started = time.process_time()
    _started_epoch = time.time()
    started_file = OUTPUT_DIR / "client_started.json.tmp"
    started_file.write_text(json.dumps({
        "test_started_at_epoch_s": _started_epoch,
        "test_started_at_perf_counter_s": _started,
    }) + "\n")
    started_file.replace(OUTPUT_DIR / "client_started.json")
    _timer = gevent.spawn(stop_at_deadline, environment, duration)


@events.test_stopping.add_listener
def record_stopping(environment, **kwargs):
    global _stopping_elapsed, _stopping_epoch
    _stopping_elapsed = time.perf_counter() - _started
    _stopping_epoch = time.time()


@events.request.add_listener
def record_request(request_type, name, response_time, response_length,
                   response, context, exception, start_time, **kwargs):
    global _attempts_recorded
    attempt_id = (context or {}).get("attempt_id")
    row = {
        "attempt_id": attempt_id,
        "started_at_epoch_s": start_time,
        "finished_at_epoch_s": time.time(),
        "method": request_type,
        "name": name,
        "response_time_ms": response_time,
        "response_length": response_length,
        "status_code": getattr(response, "status_code", None),
        "pod_name": response.headers.get("X-Pod-Name") if response is not None else None,
        "success": exception is None,
        "error": str(exception) if exception is not None else None,
        "validated_response": (context or {}).get("validated_response"),
    }
    _requests_file.write(json.dumps(row, allow_nan=False) + "\n")
    _attempts_recorded += 1
    _pending_attempts.pop(attempt_id, None)


@events.test_stop.add_listener
def finish_recording(environment, **kwargs):
    if _requests_file is not None:
        _requests_file.close()
    elapsed = time.perf_counter() - _started
    if _timer is not None and _timer is not gevent.getcurrent():
        _timer.kill(block=False)
    result = {
        "protocol_version": "hpa-pilot-1",
        "timing_protocol_version": 2,
        "test_started_at_epoch_s": _started_epoch,
        "test_started_at_perf_counter_s": _started,
        "test_stopping_at_epoch_s": _stopping_epoch,
        "test_stopped_at_epoch_s": time.time(),
        "elapsed_test_to_stop_s": elapsed,
        "active_generation_s": _stopping_elapsed,
        "drain_s": elapsed - _stopping_elapsed if _stopping_elapsed is not None else None,
        "pilot_timer_stop_requested_s": _stop_requested_elapsed,
        "pilot_timer_fired": _stop_requested_elapsed is not None,
        "native_run_time_s": environment.parsed_options.run_time,
        "load_process_cpu_s": time.process_time() - _cpu_started,
        "locust_cpu_warning_emitted": bool(getattr(environment.runner, "cpu_warning_emitted", False)),
        "request_accounting_version": 1,
        "request_attempts_started": _attempts_started,
        "request_attempts_recorded": _attempts_recorded,
        "unresolved_request_attempts": _pending_attempts,
        "locust_request_count": environment.stats.total.num_requests,
        "locust_failure_count": environment.stats.total.num_failures,
        "requested_users": environment.parsed_options.num_users,
        "requested_run_time_s": environment.parsed_options.pilot_duration,
    }
    (OUTPUT_DIR / "client_timing.json").write_text(json.dumps(result, indent=2) + "\n")


class HpaSentimentUser(HttpUser):
    wait_time = constant(0)

    @task
    def predict(self):
        global _attempts_started
        _attempts_started += 1
        attempt_id = _attempts_started
        _pending_attempts[attempt_id] = time.time()
        with self.client.post(
            "/predict",
            json=PAYLOAD,
            context={"attempt_id": attempt_id},
            headers={"Connection": "close", "Accept": "application/json"},
            timeout=(5, 20),
            allow_redirects=False,
            catch_response=True,
            name="/predict",
        ) as response:
            if response.status_code != 200:
                response.failure(f"Expected HTTP 200, got {response.status_code}")
                return
            pod = response.headers.get("X-Pod-Name")
            if not pod or not POD_PATTERN.fullmatch(pod):
                response.failure(f"Unexpected or missing X-Pod-Name: {pod}")
                return
            try:
                body = response.json()
                if not isinstance(body, dict):
                    raise ValueError("Response JSON is not an object")
                for key in ("label", "app_version", "model_revision"):
                    expected = WORKLOAD["expected_label" if key == "label" else key]
                    if body.get(key) != expected:
                        raise ValueError(f"Unexpected {key}: {body.get(key)}")
                score = body.get("score")
                if isinstance(score, bool) or not isinstance(score, (int, float)) or not math.isfinite(score) or not 0 <= score <= 1:
                    raise ValueError("Invalid prediction score")
                response.request_meta["context"]["validated_response"] = body
            except (ValueError, TypeError) as exc:
                response.failure(str(exc))
