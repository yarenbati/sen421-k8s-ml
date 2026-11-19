# Resource analysis policy, version 2

Date: 2026-11-20. Implementation version: `resource-analysis-2`.

This revision clarifies the scope of derived summaries, adds temporal
diagnostics, and makes identity/configuration inconsistencies global resource
analysis issues. It does not change load generation, model behavior, CPU/memory
limits, or the active-interval/window selection rule. Apply this analysis
version consistently to every A/B/C run used in one comparison. Preserve raw
files and earlier derived outputs, including the version 1 A1 analysis.

## What is calculated

The reported means are arithmetic means of eligible, distinct, complete
aggregate observations. Maxima are maxima observed in that same set. They
are not full-load time averages or guaranteed physical peaks.

Two eligible observations are only a minimum for publishing this descriptive
sample summary. They do not establish temporal representativeness. The
canonical flag is `eligible_observation_summary_available`;
`resource_summary_available` remains a compatibility alias. Neither means
that all stages of a run have been represented. The tool does not certify
representativeness or calculate a whole-run resource time average.

## Expose which periods are represented

Report both the number and location of observations. Version 2 provides:

- In-window collection, complete-aggregate, and distinct-aggregate counts.
- Complete/excluded collection fractions with their observation-count basis.
- First/last new eligible collection offsets and boundary/interior gaps.
- Six equal time bins containing collection, eligibility, and exclusion counts.
- An observation CSV with exact collection offsets, exclusion kinds/reasons,
  running API names, and eligible per-pod CPU window bounds.

These diagnostics use recorded collection times. They do not measure a
continuous fraction of CPU time, infer what happened between polls, or make
state and Metrics API reads atomic. Repeated cached vectors are not counted
as new observations in later bins. Read CPU window bounds separately when
interpreting collection delays.

No new automatic percentage cutoff is introduced. Show missing periods and
explain what they prevent the data from establishing. Resource comparison
eligibility still requires review of the protocol, original runner status,
and these temporal diagnostics.

## Distinguish exclusions from integrity problems

Missing/stale metrics, windows crossing the active boundary, and windows
predating a current container's start are observation exclusions. They do
not establish that resource consumption was zero. With no running container
identified at a snapshot, a zero aggregate is not invented.

Image or pod/container identity disagreement, a restarted/ambiguous running
container, duplicate/conflicting metric identities, and saved configuration
disagreement are global resource analysis integrity problems. An affected
row is marked and the problem is also added to `analysis_integrity_issues`.
Other good observations do not clear that global flag. The resource means
and maxima remain unavailable for that analysis. Original service outcomes
are retained independently, including HTTP failures and restarts.

Deployment controls check UID, template, and fixed-case desired replicas.
HPA controls check the initial and final UID/specification, and active HPA
frames check Deployment/HPA identity and specification plus API workload
configuration. These checks concern recorded snapshots, not an unobserved
continuous trace of every configuration change.

## HPA startup limitation

Running but not-Ready containers are included when their metrics are eligible.
If a new running pod has no suitable metric, the aggregate is unavailable.
Such exclusions can be concentrated around HPA scale changes and startup.
The mean of remaining observations can therefore favor later steady periods.

Present the exclusion timeline with the replica/Ready timeline. Describe
these results as eligible-observation means and observed maxima. They do not
establish HPA's full-load resource average, startup CPU cost, or cost savings.
Complete API/container accounting over time would require additional
instrumentation and a separately defined measurement method.

## Reanalyze existing evidence

Reprocess the existing A1 raw directory into a new output directory:

```bash
python3 scripts/analyze_resources.py \
  results/preliminary/load_pilot/20261119T205929Z-c6bf093b \
  --case A \
  --output-dir results/analysis/load_comparison/A1-v2
```

This does not rerun a load test or overwrite the existing A1 output. Every
derived result records the script and policy hashes along with input hashes.
Use a different new directory when intentionally repeating an analysis.
