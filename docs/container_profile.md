# Preliminary container startup and memory profile

This is a preparatory resource-budget check before the Kubernetes pilot. It
extends source checkpoint `6ca6abf`. Use the same built image for every repeat.
Run the script from Ubuntu/WSL on the same computer that runs Docker Desktop.
Only Python's standard library and the Docker CLI are needed on the host.

## Profiler 2.0: Docker statistics parsing fix

The first laptop run (`20261027T125946Z-01dc9af2`) served 235 successful
requests and recorded no OOM events, but was invalid because every statistics
line failed JSON decoding. The old reader expected plain JSON; Docker's
streaming renderer can wrap the formatted output in ANSI CSI cursor/erase
sequences. Version 2.0 removes these presentation sequences before decoding,
ignores lines containing only whitespace or those sequences, and preserves
every original line in `stats_raw.jsonl` as an escaped JSON string. Other
malformed output still invalidates a run; errors now include an escaped preview.

Keep the original invalid session for the audit trail. Collect all three
repeats in a new session with version 2.0; never edit `valid` by hand. The image,
resource limits, request payload, and phase durations remain the same. This is
a host-side reader fix and does not require rebuilding the API image.

The reader fix was checked with a fake Docker CLI and a local HTTP fixture:
plain JSON, current and older ANSI frame layouts, raw-line preservation,
malformed JSON rejection, failed response validation, OOM detection, premature
statistics stream termination, aggregation, and cleanup of owned containers.
These checks do not replace a real Docker/model run on the target laptop.

## Procedure

Stop the interactive container first, from the command terminal:

```bash
docker stop sen421-api
```

If a separate native Uvicorn process is still running from the earlier WSL
exercise, stop it with Ctrl+C in its own terminal. Close unrelated heavy jobs
and keep power settings consistent across repetitions.

Run from the project root:

```bash
python3 scripts/profile_container.py
```

Default protocol: three fresh containers sequentially; 1 CPU quota; 1536 MiB
RAM ceiling; no container swap (`--memory-swap=1536m` equals `--memory`); port
18080; up to 120 seconds to become ready; five seconds idle; then 30 seconds
of closed-loop requests from four host-side clients without think time. Each
client waits for its current response before sending another request. In-flight
requests are allowed to finish, so the observed load phase can exceed 30 seconds.

The fixed English input repeats `This film was surprisingly good.` thirty
times, remains below the API's character limit, and exercises its existing
128-token truncation limit. All repeats use this identical input. This differs
from the earlier short-text Python measurements and must be reported separately.

The script resolves the image ID once, uses it for all runs, creates unique
container names, and cleans up only containers it created. It never rebuilds
the image or stops unrelated containers. A readiness failure, request error,
unexpected response, missing idle/load samples, or detected OOM makes a run
invalid and stops further repeats. Logs and partial results are retained.

The default run normally takes a few minutes. Ctrl+C triggers cleanup of the
current test container. If Docker itself stops responding, check for remaining
containers whose names begin with `sen421-profile-` before the next session.

## Measurement definitions

| Field | Meaning |
| --- | --- |
| `start_command_to_first_ready_s` | Host monotonic time immediately before invoking `docker start` to observing the first successful `/ready` response. Includes CLI/start overhead and readiness polling; excludes image download, image build, and container creation. |
| `sampling.phases.*.sampled_memory_max_mib` | Largest Docker CLI memory sample observed during startup, idle, or load. CLI values are rounded. The sampler begins just after `docker start` returns. A short startup may have no startup sample, represented as null. |
| `cgroup_lifetime_peak_mib_including_probes` | cgroup v2 `memory.peak`, if available, across startup and load. Includes file cache, kernel memory, and small probe processes. The probe can increase the peak, so this is not an application-only RSS figure. |
| `cpu_counter_delta` | cgroup v2 counters after load minus counters before load, including the small probes around the window. Throttling is expected under sustained CPU quota pressure and is not by itself proof of a thread-setting bug. |
| `load.*latency*` | End-to-end HTTP latencies for successful requests during this preliminary closed-loop load. Includes queueing, HTTP connection and JSON overhead. Not pure model inference latency. |

Docker CLI memory subtracts inactive file cache on Linux. The cgroup peak does
not make that subtraction. Keep these two memory measures, and the earlier
process peak RSS, distinct. If cgroup files cannot be read, fields are null and
the corresponding error text is preserved; do not replace unavailable values
with a measured zero. Kernel cgroup peak covers the container's lifetime, not
an exact per-phase peak.

Each repeat starts a fresh process but reuses the host's filesystem cache. Call
this a fresh-container startup measurement, not an image-pull cold-start test.
The host-side sampler and traffic generator share the laptop with the service.
The generated traffic, sampling, and access logging contribute measurement
overhead. This preliminary profile does not establish Kubernetes capacity,
autoscaling behavior, a p95 SLO, or cloud cost savings.

## Evidence

Each invocation creates a new timestamp/UUID directory beneath
`results/preliminary/container_profile/`. It contains:

- `metadata.json`: image ID, source commit, dirty/untracked state, profiler hash,
  Python/Docker environment, limits, and workload.
- `run_01/` through `run_03/`: `stats_raw.jsonl` with untouched CLI lines,
  decoded `stats.jsonl`, `requests.jsonl`, server logs,
  cgroup counter outputs, and a per-run summary.
- `summary.json`: all run summaries and the mean, sample standard deviation,
  minimum, and maximum for startup time and lifetime cgroup memory peak.

The script is initially untracked when copied into the project; its SHA-256
and the Git status are saved with the results. Commit the validated profiler,
protocol, and resulting evidence as the next reproducibility checkpoint.
Never pool these preliminary data with the final A/B/C experiments.

## What to decide afterwards

Inspect all three runs for errors, OOM events, missing samples, sampling gaps,
and the two memory definitions. Use the results with a safety margin as an
initial pod memory budget. Account separately for the Kubernetes node/control
plane, metrics components, Nginx, the traffic generator, and temporary rolling
update overlap. Validate that budget again inside Kubernetes before freezing
the final experiment protocol. Three idle copies plus a surge are not a
guaranteed upper bound if terminating pods overlap.

## Official references

- https://docs.docker.com/reference/cli/docker/container/stats/
- https://github.com/docker/cli/blob/master/cli/command/container/stats.go
- https://docs.docker.com/engine/containers/resource_constraints/
- https://docs.kernel.org/admin-guide/cgroup-v2.html
- https://docs.python.org/3.14/library/urllib.request.html
