# Analyze saved API resource measurements

`scripts/analyze_resources.py` calculates the resource summaries defined in
Sections 6 and 7 of `docs/protocol.md`. It uses Python's standard library.
It reads a saved run and writes derived JSON/CSV files in a separate directory.
Running the analyzer does not execute a new load test.

## Run it

For the November 19 one-replica verification pilot:

```bash
python3 scripts/analyze_resources.py \
  results/preliminary/load_pilot/20261119T200944Z-ecffc702 \
  --case A
```

Use `--case B` for a recorded three-fixed-replica run and `--case C` for an
HPA run. The analyzer checks the run metadata and initial pod identities
against that selection. The four-replica capacity pilot is outside A/B/C.

The default output location is a new, uniquely named directory under
`results/analysis/preliminary/`. Its full path appears in the terminal JSON.

| Output | Purpose |
|---|---|
| `resource_summary.json` | Counts, exclusions, source status, derived metrics, and hashes |
| `resource_observations.csv` | Each collection's timing, eligibility, totals, and exclusion reason |
| `resource_time_bins.csv` | Eligibility and exclusions in six equal parts of the active interval |

For a chosen new output directory, add `--output-dir <directory>`. Existing
output directories are not overwritten, and outputs cannot be placed inside
the raw input run directory.

## Inputs and checks

The analyzer reads `metadata.json`, `client_timing.json`, `summary.json`,
`resource_samples.jsonl`, and `pods_before.json`. A/B also requires
`pods_after.json` to check that the fixed container identities did not change.
Saved Deployment and HPA controls are checked for configuration changes.
For C, each active resource frame's Deployment, HPA, pod configuration,
and running container identities are checked against the initial controls.
Missing controls or identity/configuration mismatches are global resource
analysis integrity issues, not ordinary missing-metric exclusions.

The active interval comes from the recorded client start and active duration,
not from the configured duration. Samples outside it are excluded. Every
included CPU window must lie entirely inside the active interval, and must
not predate the current container's recorded start when that start is known.
An endpoint wall-clock/monotonic discrepancy above one second is treated as
an analysis integrity issue because it makes timestamp selection uncertain.
This is an analysis guard, not a change to load generation.

Running API containers are included even if not Ready. Every identified
running API container needs fresh metrics before a response can supply a
complete aggregate. Missing readings are recorded, not filled with zero.
Waiting containers are not described as running processes. Kubernetes state
and metric queries are not atomic, so the totals remain approximate snapshots.

CPU is summed in cores and memory working set in MiB for each complete
response. Repeated identity/timestamp vectors are counted once. Conflicting
values for the same vector cause an integrity issue. At least two distinct
eligible aggregate observations are required for a resource summary.

## Interpret the result

`analysis_complete` means the analysis finished. `resource_summary_available`
is retained as an alias for `eligible_observation_summary_available`: at
least two eligible distinct complete observations and no identified integrity
issue allow these observation summaries to be calculated. This does not
certify coverage or temporal representativeness. The original runner's status is retained under
`source_runner_status`; resource availability does not certify the whole run
or make a service failure disappear.

`sampled_total_cpu_cores` and `sampled_total_working_set_mib` each contain the
arithmetic mean and maximum of distinct eligible complete snapshots. They
are not exact time averages, physical peaks, or billing quantities. Across
repetitions, summarize these per-run values separately; do not pool all
snapshots and give runs with more samples greater weight.

`full_run_time_average_available` remains false and
`temporal_representativeness` remains `not_certified`. Inspect
`temporal_diagnostics`, the six time bins, and the observation CSV alongside
the means. The diagnostics show collection/exclusion fractions, first/last
new eligible collections, and gaps including the active-interval boundaries.
These are collection-time diagnostics, not a percentage of CPU time measured.
CPU window bounds are also exposed in the CSV for eligible observations.

New HPA pods can lack eligible metrics while loading. Their missing periods
must remain visible; the later eligible observations do not reconstruct
those startup costs. See [the version 2 analysis policy](resource_analysis_v2.md).

For a synthetic illustration, total CPU snapshots of 2.4 and 2.6 cores have
a sample mean of 2.5 and a sampled maximum of 2.6. Summing each pod's maximum
from unrelated timestamps is a different calculation and is not used here.

If the resource summary is unavailable, the tool still saves the observation
table and reasons, prints its JSON, and exits with status 1. Raw service
results remain in the source directory. Preserve the output when diagnosing
missing measurements; do not replace service-failure outcomes with better runs.

Hashes of input files, the analysis script, and the current local protocol
are retained so the calculation can be traced to the actual inputs and code.

## Verify the calculations

```bash
python3 -m unittest discover -s tests -p 'test_resource_analysis.py' -v
```

The tests use synthetic saved-data fixtures with known answers. They check
window boundaries, deduplication, whole-response totals, HPA running/not-Ready
containers, missing data, identity changes, source failures, clock issues,
and preservation of raw files. They do not measure real model performance.
