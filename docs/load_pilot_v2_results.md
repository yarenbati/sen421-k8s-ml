# Protocol 2: three-replica concurrency pilots

Recorded on 27 October 2026 from the development-machine output. The timing
correction and retained invalid session were committed and pushed at `ac1c9cc`.
These are two exploratory runs, one per user setting, before final protocol
freeze. They are not repeated measurements of a single configuration.

## Sessions and duration checks

Both runs used three API replicas, the same model/image, per-pod limits, fixed
long text, connection-close policy, direct NodePort route, and protocol 2.
The whole node budget remained 6 CPUs / 6 GiB. Increasing user count also
increased the derived spawn rate, retaining the nominal one-second ramp policy.

| Users | Session | Requests | Errors | Active generation (s) | Drain (s) | Total (s) |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 1 | `20261027T181202Z-d31edb8a` | 325 | 0 | 60.028726 | 0.091575 | 60.120301 |
| 6 | `20261027T181309Z-4cbe6965` | 473 | 0 | 60.020159 | 1.113272 | 61.133430 |

Both summaries report `complete: true`, `protocol_version: 2`, `valid: true`,
no failures, a fired custom pilot timer and native CLI run time 0. Active
generation lasted the requested duration; drain was recorded separately.
The timing correction made the duration definition consistent. Performance
changes relative to older runs cannot be attributed solely to the timer fix.

## Successful request performance

Completion rate divides completed requests by total time including drain.
Latency includes connection establishment and covers all successful completions.
P95 uses the raw-sample linear-interpolation definition in the protocol.

| Users | Successful requests/s | Mean (ms) | Median (ms) | p95 (ms) | Maximum (ms) |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 5.4058 | 184.7110 | 171.5507 | 238.9320 | 1351.0916 |
| 6 | 7.7372 | 767.6103 | 719.6452 | 1433.9993 | 1794.1424 |

Across these observations, increasing concurrency from one to six users gave
a completion-rate ratio of 1.431 and a p95-latency ratio of 6.002.
This compares user concurrency at the same replica count. It is not a
replica-scaling speedup measurement or proof of maximum capacity.

The candidate 300 ms p95 target was met in this one-user run and was not met
in the six-user run. The one-user maximum was still 1.351 s; meeting a p95
criterion does not bound every response. Treat these as workload-calibration
observations, not a final SLO guarantee.

## Routing and resources

| Pod suffix | One-user validated requests | Six-user validated requests |
| --- | ---: | ---: |
| `5h6pd` | 109 | 153 |
| `gxwps` | 115 | 146 |
| `xm4cp` | 101 | 174 |

All expected pods served validated responses. The full pod-name prefix was
`sentiment-api-6ddb479b9d-`. The controller confirmed stable pod/container/image
identities and zero initial/final restarts in both runs.

- No memory-event increases, including OOM, were recorded for the node or API
  containers in either run. Their stored lifetime memory peaks did not change.
- Node lifetime memory peak remained 3067.37890625 MiB. It was already present
  before these runs; it is not a new load-only peak.
- Sampled per-container maximum working sets were approximately 348-376 MiB.
  Per-container maxima need not occur simultaneously.
- With six users, one sampled CPU reading approached 0.997 CPU against a
  1-CPU container limit. Higher concurrency, queueing and shared-host effects
  are hypotheses to investigate; their individual contributions are not
  isolated by these runs.
- Both runs retained 13 resource polls, with 4-5 distinct metric timestamps
  per pod. Poll counts are not counts of independent CPU measurement windows.
- Locust reported no high-CPU warning. Recorded load-process CPU times were
  0.8103 s and 1.8798 s for the one-user and six-user runs respectively.
- The periodic CSV snapshots contained 324 and 472 requests. Final raw logs
  and Locust event counters agreed on 325 and 473 respectively.

## Next matched pilot

Keep six users and protocol 2, and measure one API replica through the same
NodePort path and with the same per-container limits. Wait until the two
removed pods have actually disappeared before starting the runner; rollout
availability alone is not a check that terminating pods have released resources.
Use `--replicas 1 --users 6` after scaling and readiness checks.

This next pilot begins the replica-count comparison. Run order, laptop power
and thermal state, host activity, cache state, short duration and one run per
setting still limit causal conclusions. Retain all runs, then freeze the
final workload/warm-up protocol and perform the required repeated comparisons.
Additional startup/rolling-update headroom remains a separate capacity check.

## Raw evidence

- [20261027T181202Z-d31edb8a summary](../results/preliminary/load_pilot/20261027T181202Z-d31edb8a/summary.json).
- [20261027T181309Z-4cbe6965 summary](../results/preliminary/load_pilot/20261027T181309Z-4cbe6965/summary.json).

The session metadata, request logs, resource samples, cgroup snapshots, Locust
CSV/report and source hashes are the authoritative evidence. Earlier protocol-1
runs and the retained duration-rejected run are not pooled into this pair.
