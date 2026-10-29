# Fixed-replica pilot comparison: one versus three replicas

Recorded on 29 October 2026 from development-machine terminal summaries.
These are exploratory observations using timing protocol 2. Each row describes
one run; they are not replicate averages or final experiment results.

## Sessions and comparable settings

| Setting | A: one replica | B: three replicas, historical |
| --- | --- | --- |
| Session | `20261029T124246Z-ea8d210f` | `20261027T181309Z-4cbe6965` |
| Locust users / spawn rate | 6 / 6 users per second | 6 / 6 users per second |
| Active generation target | 60 s | 60 s |
| Measured active generation (s) | 60.015607 | 60.020159 |
| Request drain (s) | 0.848496 | 1.113272 |
| Total test-to-stop duration (s) | 60.864103 | 61.133430 |
| Completed / valid | true / true | true / true |
| Requests / errors | 387 / 0 | 473 / 0 |

Both runs used `sen421-ml:v1`, the pinned DistilBERT revision, one Uvicorn
worker and the same per-container thread settings. Each API container requested
1 CPU / 1 GiB and was limited to 1 CPU / 1536 MiB. The outer kind node budget
was 6 CPUs / 6 GiB with no extra swap allowance. Three replicas therefore
provide a larger total application resource budget than one replica.

The route was localhost:8080 through kind's NodePort 30080 to the API, with
connection close on each request. The input was the same positive sentence
repeated 30 times. Locust used a closed-loop workload with zero think time:
six users specifies concurrency, not a fixed requests-per-second arrival rate.
The protocol included ramp-up and initial long-text calls, with no separate
load warm-up window. Source hashes and actual runtime identities are retained
in each session's metadata; the last confirmed repository checkpoint before
the one-replica run was `1fea762`.

## Observed performance

Completion rate uses the full test-to-stop duration including drain. Latency
statistics use successful raw requests; p95 uses linear interpolation.

| Metric | A: one replica | B: three replicas, historical |
| --- | ---: | ---: |
| Successful completions/s | 6.3584 | 7.7372 |
| Mean latency (ms) | 937.6116 | 767.6103 |
| Median latency (ms) | 928.9023 | 719.6452 |
| p95 latency (ms) | 1070.5766 | 1433.9993 |
| Maximum latency (ms) | 1240.9160 | 1794.1424 |
| Errors | 0 | 0 |

Across these two observations, B completed 21.68% more requests per second
and its mean latency was 18.13% lower. Its p95 was 33.95% higher. The higher
p95 must be retained and discussed alongside the throughput improvement.
Neither six-user observation met the candidate 300 ms p95 target.

These numbers do not establish that three replicas are the preferred
configuration, a causal scaling gain, or a statistically reliable difference.
The runs took place on different days, with a Docker/cluster restart between
them. Power state, host activity, thermal state, cache state, pod age and
request-routing variation were not controlled across the pair. Short duration,
one observation per setting and the closed-loop client model further limit
conclusions. The single shared host also prevents extrapolation to a
multi-node cloud cluster.

Queueing, backend selection and shared-host contention are possible
explanations to investigate, not established causes of the p95 difference.
Do not change the workload or resource limits merely to obtain a preferred
result. Keep all valid and invalid attempts with their original flags.

## One-replica resource and measurement checks

The responding pod was `sentiment-api-6ddb479b9d-pgp2b`; it served all 387
validated responses. The run summary reported no failures, Locust exit code
0, and an aligned timer. Active generation plus drain reconciles with total
duration. All 387 final request events agreed with Locust's final counter.
The periodic CSV contained 381 requests, a periodic snapshot rather than the
authoritative final count.

| Observation | One-replica value |
| --- | ---: |
| Resource polls | 13 |
| Distinct Metrics API timestamps | 5 |
| Largest polling gap (s) | 6.0921 |
| Sampled maximum CPU (cores) | 0.999024 |
| Sampled maximum working set (MiB) | 394.347656 |
| Container lifetime memory peak before (MiB) | 513.460938 |
| Container lifetime memory peak after (MiB) | 565.667969 |
| Node lifetime memory peak before and after (MiB) | 3072.148438 |
| Container CPU usage delta (s) | 60.822508 |
| Container throttled-time delta (s) | 0.611845 |
| Locust process CPU time (s) | 0.909926 |

The sampled CPU maximum was close to the container's 1-CPU ceiling. It is
not a test-wide average or proof of exclusive access to a physical core.
No recorded memory-event counters increased, including OOM/OOM-kill counters,
for either the container or the node. Locust emitted no high-CPU warning.
This does not prove the load generator had no effect on the shared host.

Working set and cgroup lifetime peak are different measures. The node's
unchanged lifetime peak was already present before the run; it is not a
new load-only peak. CPU counter deltas bracket collection as well as load,
and throttled time alone does not diagnose an incorrect thread setting.
This one-pod run does not establish rolling-update or extra-pod headroom.

## Recovery before the run

An earlier attempt, `20261029T123327Z-9fb65e71`, stopped during preflight
because the Kubernetes management API at localhost:41427 was unreachable.
Its summary remained `complete: false`, `valid: false`; it is excluded from
performance comparisons. It did not reach the load-generation phase.

After Docker became available, the node was Ready and the existing three
API containers each showed one restart. To satisfy the pilot's zero-initial-
restart requirement, the Deployment was scaled to zero, deletion of the
old API pods was awaited, then it was scaled to one. The new pod was Ready
with zero restarts and returned resource metrics before measurement. This
was test preparation, not a timed self-healing or rolling-update experiment.
The original incomplete attempt must not be relabelled as valid.

## Next controlled checkpoint

Repeat the three-replica, six-user pilot in the current running session using
the same protocol, image, payload, connection policy and resource limits.
Wait for all three API pods to be Ready with zero restarts and for metrics
to be available for each. Keep the laptop's power state and host activity
consistent, and record any changes. This repeat reduces the different-day
confound; a single same-session pair still does not isolate replica count.

Retain the historical three-replica run as well as the new run. Inspect
latencies and per-pod request distribution, then complete capacity checks
and final workload/warm-up definitions. Final A/B/C experiments require the
planned independent repeated runs, deliberate run ordering, and mean and
spread across runs. Requests within one run are not independent experiment
replicates. A configuration recommendation must use the final latency,
throughput, resource and resilience evidence together.

## Evidence links

- [A: one-replica summary](../results/preliminary/load_pilot/20261029T124246Z-ea8d210f/summary.json)
- [B: historical three-replica summary](../results/preliminary/load_pilot/20261027T181309Z-4cbe6965/summary.json)
- [Incomplete preflight attempt](../results/preliminary/load_pilot/20261029T123327Z-9fb65e71/summary.json)
- [Earlier protocol-2 concurrency pilots](load_pilot_v2_results.md)
- [Load protocol and metric definitions](load_pilot.md)

The corresponding session directories retain raw request logs, timing,
resource samples, cgroup snapshots, configuration and source hashes, and
the generated Locust report. This document summarizes reported results;
it does not replace those raw files. Preserve an actual terminal or Locust
report screenshot as report evidence.
