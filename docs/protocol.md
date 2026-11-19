# Experimental Protocol

Status: Draft — final experiment conditions are being defined.

## 1. Purpose and research question

This study compares three deployment configurations of the same
machine learning inference API: one fixed replica, three fixed replicas,
and CPU-based horizontal autoscaling between one and three replicas.

The load comparison will use six concurrent users for 180 seconds
per run. Each configuration will be tested three times.

Research question:
Under this workload, how do the three configurations differ in
p95 response time, successful requests per second, error rate,
CPU usage, and memory usage?

The results will be used to recommend a configuration for this
workload and explain its performance and resource trade-offs.

For the autoscaling configuration, the experiment will also measure
how long additional replicas take to become Ready and how long
the system takes to return to one replica after the load ends.

## 2. Configurations

| ID | Configuration | Initially Ready API pods | Replica control |
|---|---|---:|---|
| A | One fixed replica | 1 | HPA disabled; replica count remains 1 |
| B | Three fixed replicas | 3 | HPA disabled; replica count remains 3 |
| C | CPU-based autoscaling | 1 | HPA controls the count between 1 and 3 |

Configuration C uses an average CPU utilization target of 60%,
relative to the configured CPU requests.

All configurations use the same API image, model revision, request
payload, and per-pod resource settings. All load-test requests
are sent through Nginx at http://127.0.0.1:8081.
## 3. Starting conditions and warm-up

### 3.1. Preparation before each run

HPA will be disabled during preparation. Before each repetition, API
pods will be recreated using the same application image and deployment
settings. Recreating pods starts fresh application processes; it does
not clear the node image cache or the host filesystem cache.

A reference Kubernetes runtime `imageID` will be recorded before the
final load comparison. Every API pod's runtime `imageID` will be saved
and compared with that reference, including new pods created by HPA.
Image tags alone are not sufficient evidence of identical images.
The application image will not be rebuilt or retagged during the load
comparison. Nginx's image identity and effective proxy configuration
will also be recorded.

The load test will start only when:

- The expected initial API pods are Running and Ready: one for A,
  three for B, and one for C.
- Initial API container restart counts are zero.
- No API pods are Pending or Terminating.
- Nginx is Ready.
- CPU and memory metrics are available for all initial API pods.

HPA remains disabled throughout A and B. For C, a fresh HPA will be
enabled after the initial API pod is ready. Before C starts, its
current and desired replica counts must both be one. No manual scaling
will be performed while HPA controls the load run or its cooldown.

Source commit, relevant source/configuration hashes, pod identities,
image identities, and effective resource settings will be recorded.

### 3.2. Application warm-up

Each API pod loads the model once during application startup. Before
becoming Ready, it performs five warm-up predictions using:

`This film was surprisingly good.`

This behavior will be verified in the application version contained
in the image used for the final experiments.

No additional full-load warm-up will be performed before the test.
The short startup sentence differs from the longer load-test payload.

Preparation and initial pod startup are outside the timed load window.
Their durations are excluded from load-performance metrics. Startup
delays of pods created during the HPA run remain part of the observed
autoscaling behavior and are not removed from the load measurements.

### 3.3. Idle baseline

After readiness and initial metric availability are confirmed, the
system will be observed without prediction load for at least
30 seconds. Readiness and monitoring checks may continue.

The initial replica count and readiness must remain stable. For C,
the HPA must remain at one current and one desired replica, with
observed CPU utilization below its 60% target.

Metric timestamps and CPU averaging windows will be saved. Repeated
readings of one timestamp are not counted as new metric observations.
Each initial API pod must have at least two distinct metric timestamps
whose CPU averaging windows fall entirely within the idle baseline.
Metrics used for baseline decisions must be no more than 45 seconds
old when collected. Future timestamps more than 10 seconds ahead of
the collection clock are treated as a clock-consistency problem.

The baseline is extended beyond 30 seconds if necessary to obtain
these updates. Each baseline attempt has a maximum duration of
120 seconds. The observations describe sampled/windowed CPU behavior;
they do not establish CPU usage at every instant.

If readiness is lost, the replica count changes, a restart occurs,
or baseline conditions cannot be established within the timeout, the
load test will not start. The preparation issue and available evidence
will be saved. A new baseline attempt begins only after the conditions
are restored. Previous attempts are retained.

Baseline observations and their actual duration are recorded separately
from load-performance measurements. The HPA runner already has an idle
baseline phase; A/B preparation and baseline evidence require an
additional verified procedure or runner changes.

## 4. Workload and request measurements

### 4.1. Request workload

The workload uses six concurrent Locust users, with a spawn rate of
six users per second. Each user sends one request at a time and starts
the next without an intentional waiting period after completion. This
is a closed-loop workload; six users do not imply a fixed request rate.

Every request sends a JSON object with a `text` field defined by
`load/workload.json`: `This film was surprisingly good. ` repeated
30 times. The API truncates model input to at most 128 tokens.

Requests use `POST /predict` through Nginx at
`http://127.0.0.1:8081`. The client uses `Connection: close`, a
5-second connection timeout, a 20-second read timeout, and no automatic
redirect following. The effective Nginx configuration must retain the
reviewed upstream connection policy throughout all runs.

### 4.2. Active generation and drain

The planned active load-generation period is 180 seconds, measured
with a monotonic clock from the Locust `test_start` event. User
spawning is included; statistics are not reset after spawning.

The existing timing approach uses the custom duration timer with
native Locust `--run-time 0`. Stop-request time, actual active duration,
and actual drain duration are recorded separately. The current timer
checks require an active duration between 180 and 181 seconds.

At the active deadline, users are instructed to stop generating load.
Executing tasks receive a configured `--stop-timeout` of 30 seconds
to finish. This is a grace period, not a guarantee of successful
completion. Recorded drain duration can include shutdown overhead;
the current timing checks allow up to 35 seconds for that measured
interval. The 20-second read timeout is a separate setting.

Forced task termination or unreconciled in-flight requests must be
identified as a completion/accounting issue. They must not be silently
counted as successful requests or treated as evidence of zero errors.
Verification of this accounting is required before final runs.

### 4.3. Request validation

A successful request must pass all of the following checks:

- HTTP status is 200.
- `X-Pod-Name` identifies an expected API backend. For HPA, backend
  identities are checked against observed Deployment/ReplicaSet-owned
  pods, rather than requiring the initial pod name to remain the only
  backend.
- The response label matches `POSITIVE` for the fixed test payload.
- Application version and model revision match the experiment settings.
- The prediction score is a finite numeric value between 0 and 1.

The label check is a response-consistency check for this workload;
it is not a model accuracy evaluation.

### 4.4. Request metrics and timing definitions

Both A/B and C use the same successful-throughput definition:

`successful completed requests / actual elapsed seconds from test_start to test_stop`

The elapsed duration includes actual active generation and actual
drain. It does not include preparation, idle baseline, or post-test
HPA cooldown. The configured 30-second grace period is not automatically
added to the denominator; the actual elapsed duration is used.

Latency statistics use successfully completed, validated requests,
including those that finish during drain. Mean, median, maximum, and
p95 will be reported. The p95 calculation uses linear interpolation
at index `(n - 1) * 0.95` in the sorted latency samples, matching the
current summary calculation.

Request failure rate is `failed recorded requests / all recorded
completed requests`, expressed as a percentage. Failures include
HTTP errors, connection/read failures, and failed response checks.
Latency and throughput are always accompanied by request/error counts
and failure rate. Missing or interrupted request accounting is
reported separately and qualifies the completeness of these metrics.

For C, scaling observations use the client timing reference: scale-up
offsets start at `test_start`; return-to-idle offsets start at
`test_stop`, after drain. Desired-count changes and observed Ready
counts are reported separately. Cooldown is observed for up to
180 seconds, requiring a return to one Ready, non-terminating API pod
and one current/desired HPA replica, held for at least 20 seconds with
valid metrics and CPU below target. These are first-observed times,
subject to the monitoring interval, rather than exact transition times.

### 4.5. Service outcomes and measurement integrity

Failures after load starts, including API errors, timeouts, OOM events,
or unexpected restarts, remain experimental outcomes. A run is not
discarded merely because the service performs poorly or HPA fails
to achieve its expected behavior.

Measurement-integrity problems, such as inconsistent request counts,
missing timing records, or a changed experiment configuration, are
identified separately. Evidence is retained and any exclusion or repeat
must have a recorded reason. A service failure and a measurement issue
may occur in the same run and must both be reported.

The updated runners distinguish measurement issues from service
outcomes. A/B additionally records separate request and resource
measurement-validity flags. Request accounting version 1 records
started, completed, and unresolved attempts. Status flags are screening
information; eligibility is checked separately for each reported metric.
Historical raw evidence is retained without rewriting earlier flags.

## 5. Repetitions and execution order

The nine planned load runs use this order:

| Block | First | Second | Third |
|---|---|---|---|
| 1 | A1 | B1 | C1 |
| 2 | B2 | C2 | A2 |
| 3 | C3 | A3 | B3 |

Each configuration appears once in each position. This reduces
systematic order effects without eliminating temperature, cache,
or background-process effects on one shared computer.

Before every run, recreate the API pods and repeat the preparation
and baseline procedure in Section 3. Runs execute sequentially.
For C, finish the cooldown observation before disabling HPA for
subsequent preparation. Record any cooldown timeout as an outcome.

Use mains power and the same power mode. Avoid intentional background
loads and simultaneous tests. Record known interruptions. Keep the
application image, resource settings, payload, users, and measurement
settings unchanged throughout the comparison.

Earlier pilots do not count as final repetitions. Protocol changes
require a new documented version and repetition of affected comparisons.
Retain all attempts and explain any measurement-related repeat.
Service failures alone do not justify replacement runs.

## 6. Resource measurement and aggregation

### 6.1. Common observation interval

The primary A/B/C resource comparison uses the actual active interval:
client test_start to test_start + active_generation_s.

Preparation, baseline, drain, and HPA cooldown are separate phases.
Monitoring targets a five-second interval; actual collection times
and gaps are retained. Repeated metric timestamps are not new readings.

### 6.2. Eligible observations

Calculate API resource totals from raw pod_metrics and recorded
pod/container identities. A/B uses its fixed pod set. C uses the
API pod state recorded with each observation.

Include running API containers even when not Ready. An aggregate
requires fresh readings for every API container identified as running.
If a required reading is missing, stale, or has an ambiguous container
identity, mark that aggregate as unavailable. Do not substitute zero
or silently omit the affected pod.

Metric timestamps must fall within the active interval and not after
collection time. CPU averaging windows must also lie entirely inside
the active interval. Apply the freshness limits from Section 3.3.

For each eligible response, sum CPU in cores and memory working set
in MiB across its running API containers. Deduplicate repeated
aggregate vectors using container identities and metric timestamps.

These are approximate aggregate snapshots: individual pod timestamps
and windows may differ, and state and metric queries are not atomic.

Do not sum individual pods' separate maximum values, which may occur
at different times. Keep Nginx and node measurements separate from
API-container totals.

### 6.3. Per-run resource summaries

Report the arithmetic mean and maximum of distinct eligible total-CPU
snapshots and total-working-set snapshots. These are sample summaries,
not exact whole-run time averages or instantaneous physical peaks.

Report collection counts, eligible aggregate counts, and missing-data
reasons. Require at least two distinct eligible aggregates for a
run-level resource summary; otherwise report it as unavailable.
Show sampled timelines and missing observations when discussing HPA.

CPU readings are averages over the Metrics API window. Memory readings
are working-set estimates. Keep process RSS and cgroup lifetime peaks
separate. Sampling can miss startup peaks. A lifetime peak recorded
before a run is not that run's measured peak.

Cgroup CPU deltas covering different phases must not be used as an
A/B/C efficiency ranking.

Reference: Kubernetes, Resource metrics pipeline.
https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/
Accessed: 2026-11-19. Use the API version recorded in this lab.

## 7. Analysis and recommendation

Calculate each metric independently for every run. For each
configuration, show the individual values, arithmetic mean, and
sample standard deviation using denominator n - 1.

For p95, summarize the three run-level p95 values. Do not pool requests
or describe their mean as a combined-request p95.

Report the eligible repetition count for every metric. Mark unusable
measurements as unavailable and explain why. Retain service-failure
outcomes even when another measurement from that run is unusable.
Show all scheduled attempts and any repeats.

Three repetitions provide descriptive evidence, not proof of general
statistical significance.

Explicitly recommend a configuration for this workload and explain
its error-rate, p95, throughput, and sampled-resource trade-offs.
Separate HPA scale behavior, actual resource use, and monetary cost.
Fewer pods on an unchanged fixed-size node do not establish a lower
node bill.

Conclusions apply to six closed-loop users, one fixed English payload,
a CPU-only model, and this single-machine local lab. These runs do not
establish a performance curve across increasing user counts or a
guaranteed service-level objective.

Container-stop, pod-replacement, and rolling-update tests, plus
security and cost analyses, require separate procedures and evidence.