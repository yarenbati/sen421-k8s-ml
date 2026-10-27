# Initial three-replica load-pilot results

Recorded from the development-machine output on 27 October 2026.
This is one exploratory run, used to validate instrumentation and plan the
final experiments. It is not a repeated A/B/C comparison.

## Traceability and setup

- Session: `results/preliminary/load_pilot/20261027T170233Z-f1edce98/`.
- Preceding source checkpoint: `917305d`, Metrics Server installation.
- Exact workload/controller hashes are retained in the session metadata;
  the load-test files were not yet committed when the pilot was run.
- Three API replicas, 6 closed-loop users, zero think time.
- Locust 2.47.0, 6 users/s spawn rate, requested run time 60 s.
- Direct NodePort path: host port 8080 to node port 30080, then API port 8000.
- A new connection per request; fixed positive text repeated 30 times.
- Same `sen421-ml:v1` image and pinned model revision as the preceding checks.
- Per-container CPU limit 1 CPU, memory limit 1536 MiB.
- Whole kind node capped at 6 CPUs / 6 GiB; its reported Kubernetes
  Capacity/Allocatable of 22 CPUs / 7835832 KiB is a separate description.
- No explicit load warm-up; the initial long-text calls and user ramp-up are
  included. The API performed its own startup warm-up before readiness.

## Observed output

| Metric | Observed value |
| --- | ---: |
| Completed / valid | true / true |
| Requests / failures | 434 / 0 |
| Test-start to test-stop, including drain | 60.2895 s |
| Successful completion rate, including drain | 7.1986 requests/s |
| Successful HTTP latency mean | 828.2711 ms |
| Successful HTTP latency median | 716.0638 ms |
| Successful HTTP latency p95, linear interpolation | 1692.0466 ms |
| Successful HTTP latency maximum | 2818.3273 ms |
| Load-process CPU time | 1.7366 s |
| Locust high-CPU warning | false |
| Resource polls / largest gap | 13 / 6.0779 s |
| Periodic CSV request count | 432 |
| Final event counter and raw-log request count | 434 |

| Pod suffix | Validated requests | Sampled maximum CPU (cores) | Sampled maximum working set (MiB) | Distinct metric timestamps |
| --- | ---: | ---: | ---: | ---: |
| `5h6pd` | 160 | 0.9969 | 377.4141 | 5 |
| `gxwps` | 138 | 0.7848 | 347.8633 | 5 |
| `xm4cp` | 136 | 0.8141 | 348.0703 | 4 |

The full pod-name prefix is `sentiment-api-6ddb479b9d-`. Individual maxima
can occur at different times; their sum is not a measured simultaneous peak.
Thirteen polls include repeated Metrics Server samples, not thirteen independent
CPU measurement windows per pod.

## Resource and validity observations

- All expected pods served validated responses. Pod/container/image identities
  remained the same, and initial/final restart counts were zero.
- Every recorded memory-event delta was zero, including OOM counters, for the
  outer node and all three API containers.
- The node's stored cgroup lifetime memory peak was 3067.3789 MiB both before
  and after the pilot. This value predates the load and did not increase.
- Container lifetime peaks also stayed unchanged: 490.5625, 469.1172 and
  483.0781 MiB. These are not new load-only peak measurements.
- The outer node's CPU throttled-time delta was 0 s. API-container deltas were
  0.298420, 0.413098 and 0.333126 s. These counters cover the broader pre/post
  probe interval. They do not identify the cause of individual slow requests.
- The final raw request count and Locust event counters agreed. The periodic
  CSV snapshot lagged the last two completions; both counts are retained.

## Interpretation

The pipeline generated concurrent traffic, validated prediction semantics and
pod identity, and collected resource data successfully. `valid: true` describes
those instrumentation and stability checks. It does not mean a latency SLO
was met.

The previously discussed example p95 target of 300 ms is not met by this
particular workload/user setting. Preserve this observation. The final SLO
must be justified for the intended workload before final measurements are
frozen; do not select it merely to make a result pass.

One pod's sampled CPU reading approached its 1-CPU limit. Inference queueing
and shared CPU/memory effects are hypotheses to investigate, not established
causes of the observed 1.692 s p95. No OOM or increase in lifetime memory peak
was observed in this run. The available evidence does not establish a need
to increase the memory limit.

There is no matched one-replica load run yet. In particular, the earlier direct
Docker profiler used a different access path, client implementation, user
count and timing protocol. Its throughput must not be treated as a controlled
baseline for a Kubernetes speedup claim.

## Next diagnostic

Keep three replicas, the same image, payload, limits and connection policy,
and reduce the Locust user count to one:

```bash
python3 scripts/run_load_pilot.py --users 1
```

The controller derives spawn rate from user count: this will use 1 user/s
instead of 6 users/s, retaining the nominal one-second ramp policy. The run
still includes ramp-up. This explores how latency changes with concurrency
under the same service path. Run order and prior warm-up also matter; it does
not isolate pure model compute from HTTP overhead, scheduling, or other
shared-host effects. Record the new session separately and compare
its successful latency distribution and resource observations with this run.
Then plan a matched one-replica pilot and rollout/startup headroom check before
freezing the final repeated experiment protocol.

Raw evidence and the workload/controller source remain the authoritative
record. This document summarizes the reported output without replacing it.
