"""Record an idle baseline without generating prediction load."""

import argparse
import hashlib
import json
import re
import time
from datetime import datetime, timezone
from uuid import uuid4

from run_load_pilot import (
    ROOT, KUBE, SELECTOR, command, get_json, quantity, stable_pods,
    utc_now, write_json,
)
from run_hpa_pilot import (
    cpu_utilization, idle_state, metric_readings, ready,
)

API = ["-n", "sen421"]
METRICS = "/apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods"
REFERENCE = ROOT / "results/preliminary/experiment_reference.json"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def seconds(value):
    parts = re.findall(
        r"([0-9]+(?:\.[0-9]+)?)(ns|us|µs|ms|s|m|h)", value
    )
    require(
        "".join(number + unit for number, unit in parts) == value,
        f"Unsupported metric window: {value}",
    )
    factors = {
        "ns": 1e-9, "us": 1e-6, "µs": 1e-6,
        "ms": 0.001, "s": 1, "m": 60, "h": 3600,
    }
    result = sum(
        float(number) * factors[unit] for number, unit in parts
    )
    require(result > 0, "Metric window must be positive")
    return result


def collect():
    frame = {
        "deployment": get_json(
            KUBE + API
            + ["get", "deployment/sentiment-api", "-o", "json"]
        ),
        "pods": get_json(
            KUBE + API
            + ["get", "pods", "-l", SELECTOR, "-o", "json"]
        ),
        "hpas": get_json(
            KUBE + API + ["get", "hpa", "-o", "json"]
        ),
        "nginx": get_json(
            KUBE + API
            + ["get", "pods", "-l", "app=nginx-proxy", "-o", "json"]
        ),
        "metrics": get_json(
            KUBE + ["get", "--raw", METRICS]
        ),
    }
    frame["collected_at"] = utc_now()
    return frame


def validate(frame, case):
    count = 3 if case == "B" else 1
    identities = stable_pods(frame["pods"], count)
    deployment = frame["deployment"]

    require(
        deployment["spec"].get("replicas") == count
        and deployment.get("status", {}).get(
            "availableReplicas", 0
        ) == count,
        "Deployment has not reached the required initial replica count",
    )

    api_specs = []
    for pod in frame["pods"]["items"]:
        spec = next(
            c for c in pod["spec"]["containers"]
            if c["name"] == "api"
        )
        limits = spec["resources"]["limits"]
        requests = spec["resources"]["requests"]

        require(
            quantity(requests["cpu"]) == quantity(limits["cpu"]) == 1
            and quantity(requests["memory"]) == 1024**3
            and quantity(limits["memory"]) == 1536 * 1024**2,
            "API resource settings differ from the protocol",
        )
        api_specs.append(spec)

    require(
        all(spec == api_specs[0] for spec in api_specs),
        "Initial API pods have different container specifications",
    )
    require(
        len({item["image_id"] for item in identities.values()}) == 1,
        "Initial API pods use different runtime images",
    )
    require(
        all(
            item["image_id"] and item["container_id"]
            for item in identities.values()
        ),
        "Missing API runtime identity",
    )

    nginx = frame["nginx"]["items"]
    require(
        len(nginx) == 1 and ready(nginx[0]),
        "Exactly one Ready Nginx pod is required",
    )
    nginx_container = next(
        c for c in nginx[0]["status"]["containerStatuses"]
        if c["name"] == "nginx-unprivileged"
    )
    require(
        nginx_container.get("ready")
        and nginx_container.get("imageID")
        and nginx_container.get("containerID"),
        "Nginx container is not ready",
    )
    nginx_identity = {
        "uid": nginx[0]["metadata"]["uid"],
        "container_id": nginx_container["containerID"],
        "image_id": nginx_container["imageID"],
    }

    readings, unavailable = metric_readings(
        frame["metrics"], sorted(identities)
    )
    require(
        not unavailable,
        f"API metrics unavailable or stale: {unavailable}",
    )

    targets = [
        h for h in frame["hpas"]["items"]
        if h["spec"]["scaleTargetRef"].get("name") == "sentiment-api"
    ]

    if case == "C":
        require(
            len(targets) == 1
            and targets[0]["metadata"]["name"] == "sentiment-api",
            "C requires exactly one HPA named sentiment-api",
        )
        hpa = targets[0]
        require(
            hpa["spec"].get("minReplicas") == 1
            and hpa["spec"].get("maxReplicas") == 3,
            "C requires HPA bounds of 1-3",
        )
        expected_metric = [{
            "type": "Resource",
            "resource": {
                "name": "cpu",
                "target": {
                    "type": "Utilization",
                    "averageUtilization": 60,
                },
            },
        }]
        require(
            hpa["spec"].get("metrics") == expected_metric,
            "C requires the reviewed 60% CPU metric",
        )

        idle_frame = {
            "hpa": hpa,
            "deployment": deployment,
            "state": {
                "ready_pods": count,
                "total_pod_objects": count,
            },
            "unavailable_metrics": unavailable,
        }
        require(
            idle_state(idle_frame)
            and cpu_utilization(hpa) < 60
            and all(row["cpu_cores"] < 0.6 for row in readings.values()),
            "C has not reached a stable one-pod idle state below target",
        )
    else:
        require(not targets, "A/B require HPA to be disabled")

    frame["parsed_api_metrics"] = readings
    frame["api_identities"] = identities
    frame["nginx_identity"] = nginx_identity

    return {
        "api": identities,
        "nginx": nginx_identity,
        "deployment_uid": deployment["metadata"]["uid"],
        "api_container_spec": api_specs[0],
        "nginx_container_spec": nginx[0]["spec"]["containers"],
        "hpa": targets[0] if targets else None,
    }


def fingerprints(state, output):
    seed = sorted(state["api"])[0]
    probe = (
        "import hashlib,json,pathlib; "
        "print(json.dumps({"
        "'sha256':hashlib.sha256("
        "pathlib.Path('/app/app/main.py').read_bytes()).hexdigest(),"
        "'argv':[s.decode() for s in "
        "pathlib.Path('/proc/1/cmdline').read_bytes().split(b'\\0') "
        "if s]}))"
    )
    runtime = get_json(
        KUBE + API
        + ["exec", seed, "-c", "api", "--", "python", "-c", probe],
        output / "api_runtime.json",
    )
    local_hash = hashlib.sha256(
        (ROOT / "app/main.py").read_bytes()
    ).hexdigest()
    require(
        runtime["sha256"] == local_hash,
        "The deployed API source differs from local app/main.py",
    )

    argv = runtime["argv"]
    require(
        "app.main:app" in argv
        and "--workers" in argv
        and argv[argv.index("--workers") + 1] == "1"
        and "--reload" not in argv,
        "The deployed API is not using the reviewed one-worker command",
    )

    config = command(
        KUBE + API + [
            "exec", "deployment/nginx-proxy",
            "-c", "nginx-unprivileged", "--",
            "cat", "/etc/nginx/conf.d/default.conf",
        ],
        output / "nginx_active_file.conf",
    )
    require(
        config == (ROOT / "k8s/nginx/default.conf").read_text(),
        "Mounted Nginx configuration differs from the local source file",
    )

    node = get_json([
        "docker", "inspect", "sen421-control-plane",
        "--format", "{{json .HostConfig}}",
    ])
    limits = {
        key: node[key]
        for key in ("NanoCpus", "Memory", "MemorySwap")
    }
    require(
        limits == {
            "NanoCpus": 6000000000,
            "Memory": 6442450944,
            "MemorySwap": 6442450944,
        },
        "Node budget differs from 6 CPU / 6 GiB",
    )

    return {
        "api_image_id": state["api"][seed]["image_id"],
        "api_source_sha256": runtime["sha256"],
        "api_command": argv,
        "api_container_spec": state["api_container_spec"],
        "nginx_image_id": state["nginx"]["image_id"],
        "nginx_container_spec": state["nginx_container_spec"],
        "nginx_configuration_sha256_lf": hashlib.sha256(
            config.encode()
        ).hexdigest(),
        "node_limits": limits,
    }


def observe(case, output, record_reference=False):
    require(
        not REFERENCE.exists()
        if record_reference else REFERENCE.is_file(),
        "Reference already exists"
        if record_reference else
        "Create the reference once with --record-reference",
    )

    first = collect()
    write_json(output / "preflight.json", first)
    initial = validate(first, case)
    expected = fingerprints(initial, output)

    if not record_reference:
        require(
            expected == json.loads(REFERENCE.read_text()),
            "Experiment reference does not match",
        )

    write_json(output / "reference_used.json", expected)
    updates = {name: set() for name in initial["api"]}
    started_epoch = time.time()
    started = time.perf_counter()

    with (output / "baseline_samples.jsonl").open(
        "w", buffering=1
    ) as stream:
        while True:
            cycle = time.perf_counter()
            frame = collect()
            frame["elapsed_s"] = time.perf_counter() - started

            try:
                current = validate(frame, case)
                require(
                    current["api"] == initial["api"]
                    and current["nginx"] == initial["nginx"]
                    and current["deployment_uid"]
                    == initial["deployment_uid"]
                    and current["api_container_spec"]
                    == initial["api_container_spec"]
                    and current["nginx_container_spec"]
                    == initial["nginx_container_spec"],
                    "Pod identity or configuration changed during baseline",
                )

                if case == "C":
                    require(
                        current["hpa"]["metadata"]["uid"]
                        == initial["hpa"]["metadata"]["uid"]
                        and current["hpa"]["spec"]
                        == initial["hpa"]["spec"],
                        "HPA identity or configuration changed during baseline",
                    )

                collected = datetime.fromisoformat(
                    frame["collected_at"].replace("Z", "+00:00")
                ).timestamp()

                for name, row in frame["parsed_api_metrics"].items():
                    stamp = datetime.fromisoformat(
                        row["timestamp"].replace("Z", "+00:00")
                    ).timestamp()

                    if (
                        started_epoch <= stamp - seconds(row["window"])
                        and stamp <= collected
                    ):
                        updates[name].add(row["timestamp"])

            except Exception as exc:
                frame["issue"] = str(exc)
                raise
            finally:
                stream.write(
                    json.dumps(frame, allow_nan=False) + "\n"
                )

            counts = {
                name: len(values)
                for name, values in updates.items()
            }
            print(
                f"Baseline {frame['elapsed_s']:.1f}s; "
                f"new in-baseline metric samples: {counts}",
                flush=True,
            )

            timeout_message = (
                "Baseline timeout: not enough fresh "
                "in-baseline metric windows"
            )
            require(frame["elapsed_s"] <= 120, timeout_message)

            if (
                frame["elapsed_s"] >= 30
                and all(value >= 2 for value in counts.values())
            ):
                break

            remaining = 120 - (time.perf_counter() - started)
            require(remaining > 0, timeout_message)
            time.sleep(min(
                remaining,
                max(0.1, 5 - (time.perf_counter() - cycle)),
            ))

    require(
        fingerprints(initial, output) == expected,
        "Runtime fingerprints changed during baseline",
    )

    if record_reference:
        REFERENCE.parent.mkdir(parents=True, exist_ok=True)
        with REFERENCE.open("x") as stream:
            stream.write(json.dumps(expected, indent=2) + "\n")

    return {
        "complete": True,
        "baseline_passed": True,
        "protocol_version": "baseline-1",
        "case": case,
        "baseline_started_at_epoch_s": started_epoch,
        "baseline_finished_at_epoch_s": collected,
        "validated_at_epoch_s": time.time(),
        "duration_s": frame["elapsed_s"],
        "distinct_metric_timestamps": counts,
        "reference_file": str(REFERENCE),
        "initial_identities": initial,
        "evidence_dir": str(output),
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--case", choices=("A", "B", "C"), required=True
    )
    parser.add_argument("--record-reference", action="store_true")
    args = parser.parse_args()

    output = ROOT / "results/preliminary/baseline" / (
        datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        + "-" + uuid4().hex[:8]
    )
    output.mkdir(parents=True)
    print(f"Results: {output}", flush=True)

    write_json(output / "summary.json", {
        "complete": False,
        "baseline_passed": False,
        "case": args.case,
    })

    try:
        command(
            ["git", "rev-parse", "HEAD"],
            output / "source_commit.txt",
        )
        command(
            ["git", "status", "--short"],
            output / "source_status.txt",
        )
        files = [
            "app/main.py",
            "scripts/check_baseline.py",
            "scripts/run_load_pilot.py",
            "scripts/run_hpa_pilot.py",
            "docs/protocol.md",
            "k8s/nginx/default.conf",
        ]
        write_json(output / "source_hashes.json", {
            name: hashlib.sha256(
                (ROOT / name).read_bytes()
            ).hexdigest()
            for name in files
        })

        result = observe(
            args.case, output, args.record_reference
        )

    except (Exception, KeyboardInterrupt) as exc:
        result = {
            "complete": False,
            "baseline_passed": False,
            "case": args.case,
            "error": f"{type(exc).__name__}: {exc}",
            "evidence_dir": str(output),
        }

    write_json(output / "summary.json", result)
    print(json.dumps(result, indent=2), flush=True)
    return 0 if result["baseline_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())