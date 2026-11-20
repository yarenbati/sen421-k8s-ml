# Recorded HPA experiment execution

`scripts/run_hpa_experiment.py` links preparation, the strict C baseline,
and an existing HPA benchmark run. It reuses the execution recorder from
`scripts/run_fixed_experiment.py`. Install both controllers before use.

## Run a planned repetition

```bash
python3 scripts/run_hpa_experiment.py --label C1
```

Use C2 and C3 only when those labels are the next unregistered planned slots.
The controller reads the registry and never registers a run automatically.

The controller checks shared load hashes against A1 and pins the reviewed HPA
runner and Locust workload. C2 and C3 also check the six HPA source hashes
against registered C1. The application and benchmark files are unchanged.

Preparation removes the named API HPA, scales the API to zero, waits for all old
API pods to disappear, and creates one new Ready pod with zero restarts. Before
creating a fresh HPA, it waits for an idle CPU metric whose complete window is
after the seed became Ready. This is an untimed preparation check, not extra
prediction warm-up or the experimental baseline.

The fresh HPA must reach current=desired=1 with valid CPU metrics below its
60% target. The existing `check_baseline.py --case C` then validates the shared
reference, stable identities, and at least two fresh in-baseline metric windows.
The controller checks the seed and HPA identities again before launching load.

The unchanged HPA runner uses six users through Nginx on port 8081. It retains
its additional 30-second idle observation, 180-second active load, request drain,
and up to 180-second cooldown with a 20-second idle hold. Preparation and the
idle observations are outside request-performance timing. No manual replica
changes occur after the HPA has been created, including during load/cooldown.

## Evidence and incomplete attempts

The execution record is:

```text
results/experiments/load_comparison/C1-attempt-1/manifest.json
```

It links the actual baseline and HPA raw-result directories, source hashes,
command logs, and child exit codes. HPA load metadata and initial pod snapshots
are compared with the baseline. Load files are checked again after the run.
`derived_payload_matches_A1` checks the payload implied by the recorded workload
and pinned request implementation; it is not a captured network request body.

`execution_complete` and `linkage_valid` do not imply functional success.
HTTP failures and unsuccessful scaling/cooldown remain recorded outcomes.
An incomplete load retains its raw directory and execution record.

Repeating the same label/attempt command reads the existing manifest without
preparing pods or generating another load. An explicit additional attempt needs
both a new attempt number and a documented reason. Keep the original attempt.

Resource analysis and canonical registry registration are separate steps.
Resource snapshots do not automatically represent the entire load interval.

## Controller validation

```bash
python3 -m unittest discover -s tests -p 'test_hpa_experiment.py' -v
```

These tests use temporary projects, fake kubectl responses, and fake child
scripts. They validate orchestration and evidence linkage, not Kubernetes
performance or model inference. Test fixtures substitute their own source pins
inside the temporary copy of the controller; production files are not modified.
