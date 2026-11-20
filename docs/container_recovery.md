# Controlled container recovery protocol

This experiment measures recovery after stopping one API container. It is
separate from the completed six-user A/B/C load comparison.

## Pilot and main roles

Choose the role before starting: exactly one of --pilot or --main is required.
Installation and offline tests do not launch a measurement.

Pilot commands also perform a real controlled container stop. Their labels
start with P- and their records are stored under
results/experiments/container_recovery/pilots. They always have mode=pilot
and included_in_main_comparison=false. They never fill main slots or freeze
the main implementation. A pilot cannot later be promoted to a main run.
Use separate one-replica and three-replica pilots to check the new recorder
before starting the six main repetitions.

## Configurations and repetition order

- R1: one fixed API replica, HPA disabled.
- R3: three fixed API replicas, HPA disabled.
- Planned order: R1-1, R3-1, R3-2, R1-2, R1-3, R3-3.
- Three repetitions per configuration; report individual results, mean and
  sample standard deviation. A non-recovery is a censored outcome, not a
  numerical duration to average or a reason to replace the run.
- The earliest complete, measurement-eligible attempt fills a slot. Additional
  attempts require a documented reason. Service failures after injection do
  not disqualify a run. All attempts and interrupted records are retained.

## Preparation

Before each repetition, disable the canonical API HPA, scale the API to zero,
wait for all old API Pods to disappear, recreate the required replicas, and
run the existing strict A or B idle baseline. Initial API restart counts must
be zero. The existing experiment reference must match.

The API image, model, probes, Nginx path/configuration, and resource settings
remain those of the load study. The first eligible main recovery run freezes
the recovery script, protocol and recorded supporting source hashes.

Run one experiment at a time. Keep power and background-work conditions stable.

## Observation and injection

- Observe for 180 seconds, using one process's monotonic clock.
- Schedule one validated POST /predict probe slot per second through 127.0.0.1:8081,
  with concurrency one, the existing workload.json text/version/revision/label,
  Connection: close, and a two-second socket timeout.
- Probes run sequentially. If a request takes too long, missed scheduled slots
  are counted and skipped. There are no catch-up or rapid retry bursts.
- This is a low-intensity availability observation, not the six-user load
  benchmark. Do not compare its latency values directly with that benchmark.
- At approximately 60 seconds, verify unchanged Ready API identities and no
  pre-injection probe failures. Select the lexicographically first API Pod.
  Verify its exact containerd ID is running using crictl inspect.
- Record the monotonic time immediately before issuing:
  docker exec sen421-control-plane crictl stop --timeout 1 EXACT_CONTAINER_ID
- This is a controlled stop with up to one second of graceful termination,
  not a guaranteed instantaneous process crash. Only the selected API
  container is stopped; the Pod object is retained.
- Preparation/readiness/probe failures before injection prevent the stop.
  Preserve the attempt record and document a retry reason.
- Record the actual injection offset. A delay over five seconds from the
  planned offset is a recovery measurement issue.

## Recovery and client observations

Poll Pod state approximately once per second. The primary recovery duration
starts before the stop command and ends at the first observed start of a
Ready streak that subsequently lasts at least ten seconds. Throughout the
streak, the selected Pod must keep its UID and image, use a new running
container ID, and have a positive restart count. Record the later hold
confirmation time separately.

This is an observed, polling-based recovery duration, including command,
runtime restart, model startup and readiness delays. It is not an exact
physical transition time. Report observation gaps; a gap over five seconds,
failed state collection, changed Nginx identity/readiness, or changed API
configuration makes the recovery comparison ineligible.

For every non-target API container, compare its Pod UID, container ID, runtime
image ID, restart count, readiness and running state with its initial state.
Store distinct changes, unavailable status fields, and their first/last
observation times. Do not infer a restart merely from a missing observation.
Any observed API identity/readiness instability before injection prevents
the stop.

After injection, unexpected non-target failures are retained as service
outcomes. They set isolated_stop_comparison_eligible=false, so that run must
not be described as the isolated effect on one container. They do not by
themselves invalidate the HTTP measurements or erase the main repetition.
comparison_eligible describes measurement usability, while
isolated_stop_comparison_eligible additionally describes observed single-fault
isolation. Report the events and this distinction alongside results. Do not
repeat a measurement solely to obtain a run without secondary failures.
The observations alone do not prove whether a secondary failure was caused
by the controlled stop or by an unrelated event.

Separately record all probe failures, successful response latencies, skipped
probe slots, the first successful response from any backend after injection,
and the first successful response from the selected Pod after observed stable
readiness. An immediate response from a surviving replica is not recovery of
the stopped replica. Report errors before/across/after the injection boundary.

Do not equate the probe failure fraction with continuous-time availability.
One-second probes can miss short disruptions. A socket timeout can increase
the gap between attempts. The full probe series is retained.

The observation window ends 180 seconds after it begins. If a qualifying
ten-second Ready streak cannot be confirmed within that window, report
non-recovery/right censoring and the actual available post-stop window.
Do not rerun simply because recovery was slow or probes failed.

Epoch times are audit information; primary intervals use monotonic time.
Record observed wall/monotonic discrepancies without mixing these clocks.

## Evidence and execution

The controller writes a deterministic directory under
results/experiments/container_recovery, containing the execution manifest,
baseline link/hash, source hashes, stop command output, raw Pod observations,
configuration snapshots, per-request probe records and the derived summary.
Repeating the same command reads its existing record without repeating the
experiment. Further attempts require --attempt N --reason TEXT.

Install and test the new files separately. A first pilot command is:

    python3 scripts/run_container_recovery.py --pilot --replicas 1 --repetition 1

After reviewing the one- and three-replica pilots, the first main command is:

    python3 scripts/run_container_recovery.py --main --replicas 1 --repetition 1

Review that result before proceeding to R3-1. After all six main repetitions,
summarize according to this protocol and commit the raw evidence as well as
the derived results. Pod deletion and rolling updates are separate experiments.
