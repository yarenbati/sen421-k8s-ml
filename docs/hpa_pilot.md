# HPA pilot: idle, load and return to idle

This functional pilot follows the verified [idle HPA checkpoint](hpa_idle_results.md).
It uses a separate HPA-aware controller and Locust file. The existing fixed-
replica pilot and its backend-identity checks remain separate, with their
original evidence unchanged.

## Experimental purpose

Observe whether the reviewed HPA can grow from one Ready API pod to three
under a bounded CPU workload and then return to one after that load stops.
Record enough raw evidence to distinguish instrumentation faults from an
observed failure to meet that functional goal.

This is one operational pilot before final protocol freeze. It is not a
final A/B/C comparison or a latency-target guarantee. Its active window is
180 s; the earlier fixed-replica pilots used 60 s. Their aggregate request
rates and percentiles must not be compared as matched measurements.

## Prerequisites and defaults

- Ubuntu WSL2, the project and Docker Desktop are running.
- The existing `run_load_pilot.py`, workload JSON and pinned Locust 2.47.0
  environment are available. The new controller reuses standard-library
  utility functions from that existing script; it does not import ML packages.
- Exactly one HPA named `sentiment-api` targets the API Deployment, with
  the configuration in [hpa_setup.md](hpa_setup.md).
- The HPA has converged to one current/desired replica and there is exactly
  one Ready Running API pod, with zero restarts and no Terminating API pods.
- Fresh CPU/memory metrics are available for that pod. `AbleToScale` and
  `ScalingActive` are True. `ScalingLimited=True` at the minimum is permitted.
- No other load generator is running. Keep and record consistent power,
  thermal and host-activity conditions. A CPU quota is not a dedicated core.

| Setting | Default |
| --- | --- |
| Controller | `python3 scripts/run_hpa_pilot.py` |
| Protocol | `hpa-pilot-1`, aligned timing mechanism 2 |
| Idle baseline observation | At least 30 s |
| Active load | 6 users, spawn rate 6/s, 180 s |
| Request drain | Locust stop timeout 30 s; recorded separately |
| Cooldown observation timeout | 180 s after the controller notices Locust exit |
| Required final idle hold | At least 20 s across observations |
| Resource/state polling target | Every 5 s, actual gaps recorded |
| Client model | Closed loop, zero think time, connection close per request |
| Request input / validation | Same long text, expected label, v1 and model revision as the fixed pilot |
| API path | localhost:8080 via NodePort 30080 |
| HPA bounds and CPU target | 1-3 replicas, 60% of requested CPU |
| Outer node budget | 6 CPUs / 6 GiB, no additional swap allowance |
| Per-container requests / limits | 1 CPU / 1 GiB requested; 1 CPU / 1536 MiB limits |

The baseline is an idle observation, not a load warm-up. The active load
includes user ramp-up and initial long-text calls on new pods. The API's
existing short-text startup warm-ups also remain in effect. Final comparison
protocols need explicit warm-up and traffic/measurement-window definitions.

## Run once

From the project root, after installing the new files:

```bash
cd ~/projects/sen421-k8s-ml
python3 scripts/run_hpa_pilot.py
```

The controller writes a unique directory under
`results/preliminary/hpa_pilot/<UTC-timestamp>-<suffix>/`. A normal cycle is
approximately 5-7 minutes, depending on the observed return to idle. Progress
shows phase, HPA desired count, Ready count, total pod objects and CPU reading.
The entire workflow is bounded; request drain and command/collection overhead
add to the configured phase durations. An interrupted or failed collection
retains the partial evidence and an incomplete summary.

Only the HPA changes replica counts during this pilot. The controller does
not apply, patch, scale or delete Kubernetes resources. Its child Locust
process uses no terminal input, an aligned custom duration timer and an outer
watchdog. Ctrl+C interrupts the pilot and stops its own load process; the
installed HPA continues operating and can shrink the idle workload afterwards.

## What is captured

- Before-state HPA, Deployment, Service, pods, events, node description,
  initial API-container cgroup scope and enforced outer-node limits.
- Source commit, working-tree status, source hashes, workload/HPA spec,
  Locust/Python/dependency versions and all requested settings.
- Raw request completions, semantic validation, response pod names, final
  Locust counters, aligned active/drain timing, CSV history and HTML report.
- Periodic HPA, Deployment and pod objects, raw Metrics API responses,
  parsed fresh readings, missing/stale metrics, Docker statistics and checked
  node-cgroup snapshots. These queries form sequential observations, not
  atomic cluster snapshots.
- Pod ownership/UIDs, container/image identities, observed restarts, Ready
  states, creation and first/last observation times.
- Before/after HPA descriptions and events, available final API logs,
  `idle_before.json`, `idle_after.json`, `observed_pods.json`, `timeline.csv`
  and the final `summary.json`.

The controller requires the same ReplicaSet owner as the seed pod and an
unchanged Deployment template, HPA object/specification and resource budget.
The dynamic client validates the captured ReplicaSet name prefix, response
content and model revision. The final analysis then requires every successful
response backend to have been observed as a real pod of that ReplicaSet.
A matching name prefix alone is insufficient to pass the measurement checks.

New Ready pods can temporarily lack CPU metrics. These gaps are recorded;
they are not replaced by zero values. Responding pods must eventually have
at least two distinct fresh metric timestamps in the collected evidence.
Freshness uses the fixed pilot's -10 s future / 45 s old allowance. Metrics
Server's 15 s resolution means a 5 s poll can return a repeated sample.
Brief intermediate pod states may occur between polls and be missed.

## Reading the result

`valid` describes the integrity of the completed measurement: reconciled raw
requests/counters, aligned timing, supported Locust completion, known backend
pods, fresh metric updates and acceptable collection gaps/cgroup continuity.
An excessive sampling gap is greater than max(20 s, twice the configured
polling interval plus 5 s).

`functional_success` additionally requires zero request-validation failures,
no observed restarts/image changes or OOM activity, at least two and then three
Ready pods observed during active load, validated requests from at least
three observed backends, and a stable return to one idle Ready pod within the
cooldown allowance. The final idle state includes the absence of Terminating
API pods and healthy HPA metric/scaling conditions.

| Result | Interpretation |
| --- | --- |
| complete true, valid true, functional_success true | Data checks and this pilot's functional goals passed. |
| complete true, valid true, functional_success false | The run yielded usable observations of a functional shortfall; inspect functional_issues. |
| valid false | Inspect measurement_issues or the collection error before using the run for conclusions. |
| complete false | Setup or collection did not finish; retained files document the attempt. |

This distinction differs from the fixed pilot's stricter combined validity
flag. HTTP/semantic failures or OOM events in a fully recorded HPA run are
retained as operational outcomes, not erased by declaring the observations
invalid. An unexpected nonzero Locust exit or missing final counters still
fails measurement checks. The command returns a nonzero status for either
measurement failure or failure of the functional goal.

Successful-request latency statistics do not hide error counts. P95 uses
linear interpolation at sorted index `(n-1)*0.95`. Completion rate divides
successful completions by the client's actual test-start-to-test-stop duration,
including drain. It does not divide by idle baseline or cooldown time.

First-observed scale offsets use the shared-host monotonic clock and sampled
states. They are observation times with polling and query-delay uncertainty,
not exact controller reaction times. The final idle offset is relative to
client stop including drain. The controller can notice child exit up to one
poll later; the raw timings retain that distinction.

Node memory events are hierarchical counters. Their before/after differences
and observed pod restart/OOM states are retained; the collector does not
claim complete per-pod cgroup histories for pods deleted during shrinkage.
The stored node memory peak is a lifetime peak, possibly predating this run.
Per-pod working-set maxima can be non-simultaneous. Desired replica bounds
do not bound all pod objects including Terminating pods during overlap.
Extra-pod and rolling-update headroom still require separate experiments.

## Reproducibility and limits

Retain all attempts and their original flags. Save a real terminal or Locust
report screenshot for course evidence. Commit the reviewed tool files, docs
and actual run directory after inspection. Personal presentation notes stay
outside the project repository.

The pilot shares one laptop between the node and load generator. Recorded
Locust CPU time and its high-CPU warning check do not establish absence of
shared-host interference. This short functional cycle does not quantify
cloud billing, provide repeated final results or rank A/B/C configurations.

## Tool validation

The supplied Python files were syntax checked. Integration fixtures exercised
real Locust 2.47.0 against a local fixture HTTP API, with simulated Kubernetes,
Docker and load-generator CPU-monitor responses. Cases covered a complete
observed 1-3-1 cycle, wrong model revision, an unobserved response backend,
OOM counters, absence of scale-up, a wrong cgroup scope, and an early external
stop. These are tooling checks, not real Kubernetes/ML performance results.
Actual cluster behavior and performance come from the development-machine run.

Official references consulted on 29 October 2026:

- [Kubernetes HPA algorithm, initialization, missing metrics and behavior](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)
- [Locust event hooks and request context](https://docs.locust.io/en/stable/extending-locust.html)
- [Locust headless operation, request drain and exit status](https://docs.locust.io/en/stable/running-without-web-ui.html)
