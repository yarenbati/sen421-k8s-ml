# Fixed-replica pilot comparison: one versus three replicas

Recorded on 29 October 2026 from development-machine terminal summaries.
These are exploratory observations using timing protocol 2. Each row describes
one run; they are not replicate averages or final experiment results. The
historical comparison below is retained, followed by two same-session runs.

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

## Same-session three-replica pilots

After the one-replica evidence was committed and pushed at `fde1c1e`, the
Deployment was scaled to three. The additional pods were `9n44n` and `f89sz`;
the existing `pgp2b` pod remained. All three were Ready with zero restarts.
The pre-run `kubectl top` output initially listed only the existing pod.
Both subsequent load summaries nevertheless passed the current protocol's
collection checks, with multiple distinct metric timestamps for every pod.
Future final-run preflight must explicitly wait for metrics for all Ready
pods, in addition to a separate defined load warm-up.

The following runs used the same six-user, 60 s protocol-2 settings. Their
recorded load intervals were sequential and did not overlap. Both are
retained; the second is not a replacement for the first.

| Metric | A: one replica | B1: three replicas | B2: three replicas |
| --- | ---: | ---: | ---: |
| Session time/suffix (UTC, 29 October) | `124246Z-ea8d210f` | `125050Z-b28fd452` | `125253Z-519d6458` |
| Completed requests | 387 | 537 | 581 |
| Errors | 0 | 0 | 0 |
| Successful completions/s including drain | 6.3584 | 8.8131 | 9.5562 |
| Mean latency (ms) | 937.6116 | 674.9779 | 624.0422 |
| Median latency (ms) | 928.9023 | 631.3558 | 555.8053 |
| p95 latency (ms) | 1070.5766 | 1206.2274 | 1314.5878 |
| Maximum latency (ms) | 1240.9160 | 1598.2521 | 1821.0741 |
| Active generation (s) | 60.015607 | 60.020808 | 60.027973 |
| Drain (s) | 0.848496 | 0.910899 | 0.770389 |

Relative to A, B1 completed 38.61% more requests/s and B2 completed 50.29%
more. Their p95 latencies were respectively 12.67% and 22.79% higher. Lower
mean latency and higher throughput therefore coexisted with a higher p95.
The higher p95 remained in the same running session. This reduces the
different-day concern but does not establish its cause or remove run-order,
pod-age, cache, power, thermal and host-activity effects. Power conditions
were not included in the supplied terminal evidence and are not assumed
to have been independently verified.

There is one A observation and two B observations in this same-session
sequence, not three independent repetitions per configuration. Do not pool
the requests as independent experimental replicates, average per-run p95s
and label the result a combined p95, or claim a statistically reliable
configuration winner. The historical B run remains available separately.

### Routing and resources for the two additional runs

| Pod suffix | B1 validated requests | B2 validated requests | B1 max working set (MiB) | B2 max working set (MiB) |
| --- | ---: | ---: | ---: | ---: |
| `9n44n` | 177 | 187 | 347.7344 | 347.4492 |
| `f89sz` | 180 | 200 | 344.8281 | 347.0312 |
| `pgp2b` | 180 | 194 | 469.1289 | 470.3359 |

The full prefix was `sentiment-api-6ddb479b9d-`. All expected pods served
validated responses. Close aggregate counts demonstrate distribution across
pods; they do not prove equal instantaneous queues or explain tail latency.
Per-pod maximum working sets are not simultaneous aggregate measurements.

Both runs reported `complete: true`, `valid: true`, no failures, a fired
aligned timer, Locust exit code 0 and no Locust high-CPU warning. Each retained
13 resource polls. B1 had 4-5 distinct metric timestamps per pod and a largest
polling gap of 5.7909 s; B2 had 6 per pod and a largest gap of 5.1225 s.
Locust process CPU times were 1.9289 s and 1.9461 s respectively. Their final
event counters agreed with raw request counts of 537 and 581. The periodic
CSV snapshots held 531 and 575 respectively.

No node or API-container memory-event counters increased in either run,
including OOM and OOM-kill. The node lifetime peak remained 3072.148438 MiB
before and after both runs. This old peak does not measure the new load-only
peak or establish spare capacity for rolling-update overlap. Recorded
per-container CPU throttling does not by itself diagnose a thread error.

## Next controlled checkpoint

Prepare configuration C, a CPU-based HPA with one to three replicas. First
verify that it can read CPU metrics and converge to one Ready pod without
load. The configuration and setup process are in [hpa_setup.md](hpa_setup.md).
CPU utilization targets are an experimental control, not a p95 guarantee.
An HPA-aware load collector must record changing pod identities and replica
counts; the existing fixed-replica runner deliberately rejects an active HPA.

Final A/B/C experiments still require a frozen workload and warm-up protocol,
the planned independent repetitions, deliberate run ordering, and mean and
spread across runs. Additional startup and rolling-update headroom, timed
resilience experiments, cost analysis, security evidence and the final
configuration recommendation remain separate milestones. A recommendation
must consider latency, throughput, resources and resilience together.

## Evidence links

- [A: one-replica summary](../results/preliminary/load_pilot/20261029T124246Z-ea8d210f/summary.json)
- [B: historical three-replica summary](../results/preliminary/load_pilot/20261027T181309Z-4cbe6965/summary.json)
- [B1: same-session three-replica summary](../results/preliminary/load_pilot/20261029T125050Z-b28fd452/summary.json)
- [B2: same-session three-replica summary](../results/preliminary/load_pilot/20261029T125253Z-519d6458/summary.json)
- [Incomplete preflight attempt](../results/preliminary/load_pilot/20261029T123327Z-9fb65e71/summary.json)
- [Earlier protocol-2 concurrency pilots](load_pilot_v2_results.md)
- [Load protocol and metric definitions](load_pilot.md)

The corresponding session directories retain raw request logs, timing,
resource samples, cgroup snapshots, configuration and source hashes, and
the generated Locust report. This document summarizes reported results;
it does not replace those raw files. Preserve an actual terminal or Locust
report screenshot as report evidence.
