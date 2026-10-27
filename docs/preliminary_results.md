# Preliminary resource measurement record

Recorded on 27 October 2026. This is a laboratory checkpoint before the
Kubernetes pilot, not the final comparative experiment report.

## Traceability

- Valid session: `results/preliminary/container_profile/20261027T141439Z-1b3f64cd/`.
- Session timestamps in directory names are UTC.
- Source checkpoints already confirmed: `6cad259` (API and initial measurements)
  and `6ca6abf` (containerization and resource snapshots).
- The subsequent profiler/documentation commit has not yet been confirmed in
  the shared execution log. Its hash should be recorded after committing.
- Profiler version: 2.0.
- Image tag: `sen421-ml:v1`.
- Observed image ID:
  `sha256:0889c73ba3d309a8b80fa13d4bf861490f9eae91889bd4fd4881832758c4fd4c`.
- Model revision: `714eb0fa89d2f80546fda750413ed43d93601a13`.

The session's `metadata.json` preserves the environment, source commit,
working-tree status, request input, and profiler hash. Its source commit
predates the commit that will record the profiler itself; this is expected and
the profiler hash identifies the exact script used.

## Protocol

Three fresh containers ran sequentially with identical configuration:

| Setting | Value |
| --- | --- |
| Container CPU quota | 1 CPU (`NanoCpus=1000000000`) |
| Container memory limit | 1536 MiB (`1610612736` bytes) |
| Swap | Disabled; total memory-plus-swap limit equals memory limit |
| Runtime user | UID/GID `10001:10001` |
| Uvicorn workers | 1 |
| Inference executor workers | 1 |
| Configured PyTorch intra-op / inter-op threads | 1 / 1 |
| Idle observation | 5 seconds after readiness |
| Load | 4 host clients, closed loop, no think time, 30 seconds |
| Input | `This film was surprisingly good. ` repeated 30 times |
| Application token limit | 128, with truncation |
| Request path | Host loopback port 18080 to container port 8000 |

Clients waited for each response before sending another request. In-flight
requests were allowed to finish after the 30-second generation deadline.
Configured server thread counts are supported by the source configuration;
the separate initial Python script printed actual thread counts of 1/1.
Those separate-process observations do not directly measure the running
server's thread configuration.

## Results

| Repeat | Start to first ready (s) | Startup CLI maximum (MiB) | Idle CLI maximum (MiB) | Load CLI maximum (MiB) | Cgroup lifetime peak (MiB) | Requests | Errors |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 1 | 8.1683 | 359.4 | 386.4 | 398.8 | 1022.6602 | 226 | 0 |
| 2 | 5.5355 | 264.6 | 340.2 | 349.8 | 351.6523 | 223 | 0 |
| 3 | 5.0231 | 296.8 | 340.4 | 350.8 | 353.8906 | 221 | 0 |

| Statistic | Mean | Sample standard deviation | Minimum | Maximum |
| --- | ---: | ---: | ---: | ---: |
| Start to ready (s), n=3 | 6.2423 | 1.6875 | 5.0231 | 8.1683 |
| Lifetime cgroup peak (MiB), n=3 | 576.0677 | 386.7620 | 351.6523 | 1022.6602 |

| Repeat | Successful HTTP latency median (ms) | Successful HTTP latency maximum (ms) | Statistics samples | Largest observation gap (s) |
| --- | ---: | ---: | ---: | ---: |
| 1 | 531.061 | 641.066 | 87 | 0.5011 |
| 2 | 546.999 | 594.776 | 82 | 0.5010 |
| 3 | 550.239 | 647.448 | 81 | 0.5009 |

All repeats had empty statistics parse-error lists, zero recorded memory
events, `OOMKilled=false`, exit code 0 after stopping, and successful removal
of the test container. The observed CPU throttled-time increments were
0.312274 s, 0.362760 s, and 0.306309 s. A high count of throttled periods alone
does not establish a PyTorch thread-setting error.

## Interpretation and boundaries

1. Startup is measured immediately before invoking `docker start` until the
   first successful readiness observation. It includes CLI/start and polling
   overhead. It excludes image build, download, and container creation.
2. Docker CLI memory samples subtract inactive file cache on Linux and are
   rounded. The cgroup peak includes broader cgroup memory accounting and
   short-lived peaks that polling may miss. The final probes may contribute.
3. The first cgroup peak is retained. Shared file-cache accounting and startup
   transients are possible explanations; the available evidence does not
   identify the exact cause. No synchronized `memory.stat` breakdown was
   captured at the moment of that peak.
4. The 1536 MiB limit is a starting point for the Kubernetes pilot. These
   sequential tests do not establish that multiple replicas, rolling-update
   overlap, and cluster components fit simultaneously.
5. HTTP latency includes connection handling, JSON processing, inference, and
   queueing from four clients sharing one inference executor. It is not
   comparable as a like-for-like measurement with the earlier short-text
   Python inference median of 20.974 ms.
6. There is one machine, one fixed text, short test windows, and three repeats.
   The load generator shares the laptop with the service. No final p95 target,
   maximum capacity, recovery guarantee, or autoscaling saving is established.
7. Fresh containers reuse host filesystem caches. The runs are not verified
   cold-cache or image-pull cold-start measurements.

## Earlier observations, kept separately

The earlier native Python run recorded cached pipeline construction of
0.23 s, first inference of 59.134 ms, and a warm median of 20.974 ms over 20
calls after five additional warm-ups. Maximum warm latency was 23.641 ms;
whole-process peak RSS was 545.4 MiB. Pipeline construction excluded Python
and library imports. RSS, Docker CLI memory, and cgroup peak are distinct.

The invalid profiler session `20261027T125946Z-01dc9af2` completed 235 successful
requests but parsed zero Docker statistics samples. It was excluded from all
aggregates. Version 2.0 handles ANSI terminal control sequences and preserves
original CLI lines in `stats_raw.jsonl`. The invalid session remains evidence
of the instrumentation issue and its correction.

## Evidence to retain

Retain the session metadata, aggregate summary, each per-run summary,
`requests.jsonl`, decoded `stats.jsonl`, original `stats_raw.jsonl`, cgroup
counter files, statistics stderr, and server logs. Keep the earlier resource
snapshot files and the profiler source/protocol in the repository.

## Sources for metric definitions

Accessed 27 October 2026:

- [Docker CLI statistics](https://docs.docker.com/reference/cli/docker/container/stats/)
- [Docker memory and swap limits](https://docs.docker.com/engine/containers/resource_constraints/)
- [Linux cgroup v2, memory interfaces and ownership](https://docs.kernel.org/admin-guide/cgroup-v2.html)
- [Docker CLI streaming renderer](https://github.com/docker/cli/blob/master/cli/command/container/stats.go)

