"""Fixed CPU inference workload; launched by scripts/run_load_pilot.py."""

import json
import math
import os
import time
from pathlib import Path

from locust import HttpUser, constant, events, task

WORKLOAD = json.loads(Path(__file__).with_name("workload.json").read_text())
PAYLOAD = {"text": WORKLOAD["text_unit"] * WORKLOAD["repetitions"]}
EXPECTED_PODS = set(json.loads(os.environ.get("SEN421_EXPECTED_PODS", "[]")))
OUTPUT_DIR = Path(os.environ["SEN421_LOAD_OUTPUT"])
_requests_file = None
_started = None
_cpu_started = None
_started_epoch = None


@events.test_start.add_listener
def start_recording(environment, **kwargs):
    global _requests_file, _started, _cpu_started, _started_epoch
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    _requests_file = (OUTPUT_DIR / "requests.jsonl").open("w", buffering=1)
    _started = time.perf_counter()
    _cpu_started = time.process_time()
    _started_epoch = time.time()


@events.request.add_listener
def record_request(request_type, name, response_time, response_length,
                   response, context, exception, start_time, **kwargs):
    row = {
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


@events.test_stop.add_listener
def finish_recording(environment, **kwargs):
    if _requests_file is not None:
        _requests_file.close()
    elapsed = time.perf_counter() - _started
    result = {
        "test_started_at_epoch_s": _started_epoch,
        "test_stopped_at_epoch_s": time.time(),
        "elapsed_test_to_stop_s": elapsed,
        "load_process_cpu_s": time.process_time() - _cpu_started,
        "locust_cpu_warning_emitted": bool(getattr(environment.runner, "cpu_warning_emitted", False)),
        "locust_request_count": environment.stats.total.num_requests,
        "locust_failure_count": environment.stats.total.num_failures,
        "requested_users": environment.parsed_options.num_users,
        "requested_run_time_s": environment.parsed_options.run_time,
    }
    (OUTPUT_DIR / "client_timing.json").write_text(json.dumps(result, indent=2) + "\n")


class SentimentUser(HttpUser):
    wait_time = constant(0)

    @task
    def predict(self):
        with self.client.post(
            "/predict",
            json=PAYLOAD,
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
            if not pod or (EXPECTED_PODS and pod not in EXPECTED_PODS):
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
