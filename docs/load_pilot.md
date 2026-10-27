# Locust and resource pilot: timing protocol version 2

This checkpoint exercises the existing three-replica API with a fixed,
concurrent workload. Its purpose is to validate load generation, resource
collection and the interpretation of latency before the final A/B/C protocol
is frozen. It is one pilot run, separate from the final repeated experiments.

## Starting point

Metrics Server was verified at `917305d`; the initial load tooling and first
pilot were committed at `a20c32c`. This document describes timing protocol 2.
The development-machine evidence showed Kubernetes Capacity and Allocatable
of 22 CPUs and 7835832 KiB memory. The outer kind node container was capped at
6 CPUs and 6442450944 bytes (6 GiB), with the same memory-plus-swap limit.
Thus the node's advertised resources and its enforced outer budget differ.
The pilot retains and checks the outer 6-CPU / 6-GiB limits. It uses absolute
resource quantities, rather than interpreting `kubectl top node` percentages
as percentages of that outer budget.

Expected setup: Docker Desktop and `kind-sen421` are running, the Deployment
`sentiment-api` has three Ready pods with zero restarts, its Service uses
NodePort 30080, and Metrics Server returns metrics for those pods. An HPA must
not be managing the API during this fixed-replica pilot.

## Load definition

| Setting | Default |
| --- | --- |
| Locust | 2.47.0, in a separate load-generator environment |
| Path | `http://127.0.0.1:8080/predict`, direct NodePort path |
| Client model | HttpUser, closed loop, zero think time |
| Users / spawn rate | 6 / 6 users per second |
| Active generation target | 60 s from the recorder's test_start, including user ramp-up |
| Explicit load warm-up phase | None in this initial pilot |
| Stop timeout | Up to 30 s to let active tasks finish |
| HTTP timeout | 5 s connection, 20 s read |
| Connections | `Connection: close` for each request; redirects disabled |
| Input | `This film was surprisingly good. ` repeated 30 times |
| Expected response | POSITIVE, finite score in [0,1], v1, pinned model revision |
| Expected pod headers | The three pod names captured before the run |
| Resource polling | Every 5 s, with actual timestamps and gaps retained |

Six users is a concurrency setting, not six requests per second. Each user
waits for its response before sending another request. Achieved throughput
therefore changes with response time. This client model does not reproduce
an externally fixed arrival rate, and a slow service also slows the offered
traffic. Make that limitation explicit when interpreting later SLO results.

The API already loads the model and performs its own short-text startup
warm-ups before becoming Ready. This pilot includes the initial long-text
calls and ramp-up. A separate, specified load warm-up and measurement window
will be needed in the final steady-load protocol. The repeated positive text
is an operational workload; it does not measure model accuracy on a dataset.

Closing connections lets new TCP connections reach Service endpoints and
makes this pilot's routing policy explicit. That policy includes connection
establishment overhead in HTTP latency. Keep it fixed across later A/B/C
comparisons, and revalidate routing if the policy changes.

## Install the load generator

Run from the project root in Ubuntu WSL2. The separate environment lives under
the existing tools directory, outside the repository:

```bash
cd ~/projects/sen421-k8s-ml
python3 -m venv ~/tools/sen421/locust-venv
~/tools/sen421/locust-venv/bin/python -m pip install -r requirements.load.txt
```

The runner uses this interpreter by its full path. No activation is necessary.
It checks the Locust version and dependency consistency, and records the
resolved dependency versions in the evidence directory. The requirements
file pins the top-level tool; the run snapshot records resolved transitive
dependencies and the Python version for later reproduction.

## Run once

```bash
python3 scripts/run_load_pilot.py
```

The controller uses Python's standard library and invokes the separate Locust
interpreter. It reads cluster resources, verifies the node and container
cgroup scopes/quotas, captures source/configuration hashes, launches Locust,
and records resource data while Locust runs. Every kubectl operation names
`kind-sen421` explicitly. API replicas and their limits are prerequisites,
not changes made by the runner.

The controller passes a custom `--pilot-duration` and disables the native CLI
timer with `--run-time 0`. A background greenlet checks a monotonic deadline
from the same `test_start` event that initializes the measurement clock.
`test_stopping` records the end of active generation, and `test_stop` records
completion after active requests have drained. `client_timing.json` separates
`active_generation_s`, `drain_s`, and their total. The outer controller retains
a watchdog to stop a stuck Locust process.

This replaces version 1's assumption that the native CLI timer and our
test-start recorder had identical origins. Details and the retained invalid
run are documented in `docs/load_pilot_timing_fix.md`. No existing run is
automatically reclassified or rewritten by this update.

The run directory is
`results/preliminary/load_pilot/<UTC-timestamp>-<unique-suffix>/`.
The controller prints resource-sample progress, then a JSON summary. A normal
run takes the load window plus interpreter startup, pre/post checks, resource
collection and any active-request drain. Follow the printed evidence path.
Preserve incomplete/invalid attempts and investigate their stated reasons.

## Validity checks

The pilot is valid only if it completes with:

- Consistent, nonempty raw request counts and final Locust event counters.
- Zero HTTP or response-validation failures; all expected pods serve validated
  requests. A 200 response with the wrong model revision still fails validation.
- The requested Locust settings, an aligned active-duration window, no reported Locust CPU warning, and
  no pod/container/image identity changes or container restarts.
- No increase in the recorded cgroup OOM counters.
- Multiple resource samples, at least two distinct metric timestamps per API
  pod, and collection gaps within the documented allowance.

Metrics timestamps may be up to 45 s old, with a 10 s future-clock tolerance.
A sampling gap above max(20 s, twice the polling interval plus 5 s) invalidates
this pilot. These are initial instrumentation checks, not performance SLOs.
The final protocol must define its own freshness and availability criteria.

Protocol 2 requires the custom timer to initiate stopping. Its stop request
and the active-generation duration must be at least the requested duration
and no more than 1 s late. Request drain may last up to 35 s, allowing the
configured 30 s graceful-stop timeout plus scheduling/teardown overhead.
Active duration plus drain must reconcile with total duration within 0.01 s.
An early external stop remains invalid; the duration bound is not loosened to
accept a shorter active window.

Locust stdout/stderr goes to `locust_console.log`. A nonzero Locust exit is
retained and makes the pilot invalid. Missing data, a cgroup scope mismatch,
or another collection error leaves `complete: false` and the available files
intact. The runner stops its own Locust process if collection is interrupted.

## Metrics and interpretation

`requests.jsonl` records every completion, HTTP status, validation outcome,
latency, responding pod, timestamps and validated response body. The summary
computes mean, median, maximum and p95 from successful samples. P95 uses linear
interpolation at index `(n-1)*0.95` in sorted samples; Locust's displayed
percentiles use histogram approximations and can differ slightly.

Failures are counted separately so latency from successful requests cannot
hide errors. Throughput in this summary divides completed requests by the
test-start-to-test-stop elapsed time, including any drain. It reports total
completion rate and successful completion rate separately. The 60 s active
setting includes ramp-up; it is not a separate steady-load measurement window.

Locust also emits CSV history and `report.html`. Its CSV statistics are periodic
snapshots and can lag the last completions. The request log is checked against
the final counters captured by the test-stop hook; the summary retains the
CSV aggregate counts separately. Do not silently mix these denominators.

`resource_samples.jsonl` retains raw Metrics API data, its CPU measurement
windows and timestamps, Docker CLI statistics, and collection timing. The
summary reports sampled maximum working sets and window-averaged CPU readings.
Repeated polls can return the same Metrics Server sample; they are not new
independent measurements. The 5 s poll is not a 5 s scrape: Metrics Server is
configured for 15 s resolution.

Before/after cgroup snapshots include memory.current, memory.peak, memory.max,
memory.events, memory.stat, cpu.max, cpu.stat and cgroup membership. Scope is
checked against 6 GiB / 6 CPUs for the outer node and 1536 MiB / 1 CPU per API
container. This avoids confusing a visible ancestor cgroup with the measured
container. The shell/cat probes themselves can contribute small resource use.

Memory peaks are cgroup lifetime peaks. These existing containers may have
reached a peak before this pilot; the before/after values preserve that fact.
A sampled working-set maximum is a different measure and can miss short
transients. The summary does not label an old lifetime peak as a load-only peak.
CPU usage/throttled-time deltas include the interval between before/after
probes; that interval also covers process startup and evidence collection.
Throttled-period counts or throttled time alone do not establish a thread
configuration error.

## Limits and next steps

This is one short run on one laptop, with a single repeated text and shared
host resources. The load generator runs outside the capped kind node but
shares the WSL/Docker host. Its CPU time is recorded and the Locust CPU warning
is checked; this does not prove the generator never affects the service.

Three stable replicas and a successful load pilot do not prove additional
startup or rolling-update headroom. The next capacity pilot must observe
startup and terminating/new-pod overlap. Four steady pods would not cover
every possible rolling-update overlap or worst-case use of all memory limits.
Final self-healing, rolling-update and HPA experiments, repeated measurements,
cost analysis and a configuration recommendation remain separate milestones.

Retain the actual terminal/report screenshot for the report's evidence.
Commit setup files and verified raw results after reviewing this first run.
Personal presentation notes and the personal GitHub guide stay outside the repo.

## Validation of the supplied tooling

The supplied files were syntax checked and the Locust HTTP client was exercised
against a fixture HTTP API. Fixture tests covered valid responses, an HTTP-200
response with the wrong model revision, a cgroup-scope mismatch and recorded
OOM activity. Kubernetes/Docker and load-generator CPU-monitor responses were
simulated in those checks; they are not project performance measurements.
Real WSL2/Kubernetes evidence comes from running the pilot on the development
machine. Timing regression checks additionally reproduced the old failure by
delaying setup before the recorder listener, verified the aligned timer with
that delay, and rejected an early external stop. No fixture performance result
is a project measurement.

## Official references

Accessed 27 October 2026:

- [Locust 2.47.0 and Python requirements](https://pypi.org/project/locust/2.47.0/)
- [Locust headless runtime and graceful stopping](https://docs.locust.io/en/stable/running-without-web-ui.html)
- [Locust HTTP tasks, validation and connection reuse](https://docs.locust.io/en/stable/writing-a-locustfile.html)
- [Locust request and test event hooks](https://docs.locust.io/en/stable/extending-locust.html)
- [Kubernetes metric definitions](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/)
- [Linux cgroup v2 interfaces](https://docs.kernel.org/admin-guide/cgroup-v2.html)
