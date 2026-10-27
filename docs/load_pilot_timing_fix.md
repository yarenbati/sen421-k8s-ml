# Pilot timing correction: protocol version 2

Recorded on 27 October 2026. This corrects the load generator's duration
control before final experiment collection. It does not tune the model or
the Kubernetes resource limits to improve a reported performance result.

## Retained observation

The one-user, three-replica session
`results/preliminary/load_pilot/20261027T174457Z-ca42c6eb/` completed 159
validated requests with zero request errors, Locust exit code 0 and no
recorded OOM activity. Its requested CLI duration was 60 s, while the
test_start-to-test_stop recorder measured 58.78875638 s.

The original controller required at least 59 s for that requested duration.
It therefore produced `complete: true`, `valid: false` with the sole reason
`Actual test duration differs from the run-time/drain allowance`.
The original raw data and summary must retain those values. Do not edit its
validity flag or delete the session. The initial six-user session
`20261027T170233Z-f1edce98` remains a valid exploratory result under its original
protocol; the two protocol versions must not be silently pooled.

## Cause in the supplied tooling

The controller incorrectly treated the native CLI run-time clock as though
it started at the recorder's `test_start` event. In Locust 2.47.0, main.py
schedules the run-time quit greenlet while initiating an asynchronous runner
start; LocalRunner later fires `test_start` in runners.py. Scheduling and
setup can separate these origins. A fixed one-second tolerance around the
wrong origin is not a reliable duration check.

The supplied output identifies the duration mismatch, but it does not trace
every millisecond of startup on the development machine. A controlled test
that delayed setup before the recorder reproduced the old rejection without
HTTP failures. The correction addresses the demonstrated origin mismatch
instead of merely accepting the shorter duration.

## Corrected duration definition

1. The custom `--pilot-duration` is the active-generation target.
2. Native `--run-time 0` disables the competing native timer. A normal native
   "No run time limit set" log line concerns that CLI timer; the custom pilot
   timer and outer controller watchdog still bound the run.
3. At `test_start`, the recorder captures a monotonic origin and starts a
   background deadline checker. It rechecks the monotonic clock after sleeps,
   so an early timer wake-up does not end the active window early.
4. At the deadline, the checker records its elapsed time and calls runner.quit.
5. `test_stopping` records the end of active generation; `test_stop` records
   the end of graceful request drain and writes final counters.

Metadata, client timing and summary identify protocol version 2. The summary
requires the custom timer to fire, rejects early external stopping, allows
at most 1 s of late active-window scheduling, and checks drain separately.
Active duration plus drain must match total test elapsed time within 0.01 s.

Every completed request remains in the raw log. Successful latency quantiles
include all validated completions, including requests that finish during
drain. Completion rate continues to use total test time including drain.
Slow requests are not filtered out because of this correction.

## Validation and next runs

Controlled checks used Locust 2.47.0 and a local fixture HTTP API:

- Old timer plus delayed setup reproduced the duration rejection.
- Protocol 2 completed the target active window in normal and delayed setup.
- An early external stop remained invalid.
- HTTP 200 with the wrong model revision remained a semantic failure.

Cluster/Docker and CPU-monitor responses were fixtures, not real development
machine measurements. Actual WSL2 results are obtained by installing this
update and recording fresh runs. Reuse the already installed Locust version;
no model/image rebuild or dependency upgrade is required for this fix.

Record fresh one-user and six-user sessions under protocol 2 before comparing
their latency and resource observations. Source hashes and the protocol marker
distinguish them from the retained earlier sessions. All sessions are pilot
evidence; the final repeated A/B/C protocol is still to be frozen.

## References

Inspected on 27 October 2026:

- Locust 2.47.0 installed package source, `locust/main.py` and `locust/runners.py`.
- [Headless run time and graceful stopping](https://docs.locust.io/en/stable/running-without-web-ui.html)
- [Test lifecycle hooks and background greenlets](https://docs.locust.io/en/stable/extending-locust.html)
