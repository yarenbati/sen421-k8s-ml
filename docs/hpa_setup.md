# Configuration C: CPU-based Horizontal Pod Autoscaler

Prepared on 29 October 2026 after the fixed-replica pilots. This document
defines the configuration and verification procedure. Its presence in the
repository does not establish that the HPA was applied or verified; runtime
evidence must be collected on the development machine.

## Purpose and configuration

Configuration A holds one API replica; B holds three; C lets Kubernetes
choose from one to three based on CPU metrics. The HPA changes the Deployment's
desired replica count. It does not add nodes or change container CPU limits.

| Parameter | Value |
| --- | --- |
| Kubernetes API | `autoscaling/v2` |
| Object / namespace | `sentiment-api` / `sen421` |
| Target | `apps/v1` Deployment `sentiment-api` |
| Minimum / maximum replicas | 1 / 3 |
| Metric | Resource CPU, average utilization |
| CPU target | 60% of CPU requests |
| Scale-up stabilization window | 0 s |
| Scale-up policy | Up to 2 added pods per 15 s |
| Scale-down stabilization window | 60 s |
| Scale-down policy | Up to 1 removed pod per 30 s |
| Policy selection | Max, with one policy in each direction |

Each API pod currently has one container requesting 1 CPU. A 60% utilization
target therefore corresponds to 600m CPU per pod on average. It is not 60%
of the laptop's CPUs, the 6-CPU outer node budget, or the node's advertised
22 CPUs. Resource utilization is calculated against requests. With one pod
using 90% of its request, the basic ratio would recommend ceil(1 * 90 / 60)
= 2 pods, before readiness, metric, tolerance and behavior adjustments.

The target leaves CPU margin below the per-container limit for this pilot.
It is an initial experimental setting, not an optimized value or a promise
to meet 300 ms p95. Both six-user fixed configurations exceeded that candidate
latency target. Final traffic calibration and repeated comparisons are still
required.

The shorter downscale window is explicit to keep local experiments practical.
It replaces the usual 300 s downscale stabilization setting for this object.
The controller considers its recent recommendations within that window;
60 s is not an exact promised wait from HPA creation or traffic cessation.
Scaling policies, metrics windows, controller reconciliation, application
startup, readiness and pod termination all affect observed convergence time.
Retain these settings across final C repetitions unless a documented protocol
revision is made before the affected experiments are repeated.

## Prerequisites

- Docker Desktop, the `kind-sen421` cluster and Metrics Server are running.
- The Deployment is healthy and CPU requests remain 1 CPU per API container.
- API pods are Ready and resource metrics are available for each Ready pod.
- No load generator is running during the idle verification.
- No other HPA controls this Deployment. Two controllers must not compete
  over the same target's replica count.

Check from the Ubuntu project directory:

```bash
cd ~/projects/sen421-k8s-ml
kubectl --context kind-sen421 -n sen421 get hpa
kubectl --context kind-sen421 -n sen421 get pods -l app.kubernetes.io/name=sentiment-api
kubectl --context kind-sen421 -n sen421 top pods --containers
```

On the first setup, the HPA list should be empty. If another HPA exists,
inspect its target before applying this one. Missing metrics for new pods
must be resolved by waiting for collection and checking Metrics Server,
rather than starting a final measurement with partial data.

## Apply and observe idle convergence

Validate against the actual API server before applying:

```bash
kubectl --context kind-sen421 -n sen421 apply --dry-run=server -f k8s/api-hpa.yaml
```

If validation succeeds, apply and observe:

```bash
kubectl --context kind-sen421 -n sen421 apply -f k8s/api-hpa.yaml
kubectl --context kind-sen421 -n sen421 get hpa sentiment-api --watch
```

The target column shows current CPU utilization and the configured 60% target.
An initial unknown reading can occur while metrics become available. Allow
the controller to reconcile; repeat observations rather than assuming a
fixed completion time. After it shows a numeric low CPU reading and one
replica, press Ctrl+C to stop the watch. This stops only the terminal watch;
the HPA controller continues running.

Confirm the complete state:

```bash
kubectl --context kind-sen421 -n sen421 get deployment/sentiment-api
kubectl --context kind-sen421 -n sen421 get pods -l app.kubernetes.io/name=sentiment-api
kubectl --context kind-sen421 -n sen421 describe hpa sentiment-api
```

For this idle checkpoint, require one desired and available Deployment
replica, exactly one Ready Running API pod with zero restarts and no remaining
Terminating API pods, and healthy metric/scaling conditions. `AbleToScale`
and `ScalingActive` should be True. `ScalingLimited` can be True at the
minimum replica boundary; inspect its reason instead of treating that
condition alone as a fault. Persistent unknown CPU or metric errors require
investigation before a load pilot.

This verifies installation and idle control. It does not prove scale-up,
recovery performance, rolling-update headroom or a final configuration winner.

## Record actual evidence after verification

Run these commands in the same terminal once the idle criteria are met.
Preserve an actual terminal screenshot separately alongside technical evidence.

```bash
hpa_record_dir="results/preliminary/hpa_setup/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$hpa_record_dir"
date -u +%Y-%m-%dT%H:%M:%SZ > "$hpa_record_dir/observed_at_utc.txt"
kubectl --context kind-sen421 -n sen421 get hpa sentiment-api -o json > "$hpa_record_dir/hpa.json"
kubectl --context kind-sen421 -n sen421 describe hpa sentiment-api > "$hpa_record_dir/hpa_description.txt"
kubectl --context kind-sen421 -n sen421 get deployment,service,pods -o json > "$hpa_record_dir/resources.json"
kubectl --context kind-sen421 get --raw /apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods > "$hpa_record_dir/pod_metrics.json"
kubectl --context kind-sen421 -n sen421 get events -o json > "$hpa_record_dir/events.json"
kubectl --context kind-sen421 -n sen421 top pods --containers > "$hpa_record_dir/top_api_pods.txt"
git rev-parse HEAD > "$hpa_record_dir/source_commit.txt"
git status --short > "$hpa_record_dir/source_status.txt"
sha256sum k8s/api-hpa.yaml > "$hpa_record_dir/source_hashes.txt"
```

These observations are sequential snapshots, not an atomic cluster snapshot.
Keep the applied HPA spec, statuses, conditions and event times. Installing
the manifest is reversible; retain all prior fixed-replica measurements.

## Interaction with the existing tooling

`scripts/run_load_pilot.py` intentionally refuses an active HPA. Its validator
requires a fixed set of pod identities and counts for the whole run.
`load/locustfile.py` also validates responses against that captured set of
pod names. These checks must not be weakened just to accept autoscaling.
The next HPA-aware load workflow must record pod lifecycles, desired/current/
Ready replicas, HPA metrics and events, and response backends over time.

While the HPA controls the Deployment, manually scaling or reapplying the
baseline `api-deployment.yaml` with its fixed `replicas: 1` can interfere with
that control. For a deliberate return to a fixed A/B experiment, remove this
HPA first, then set the intended fixed count and wait for a stable baseline:

```bash
kubectl --context kind-sen421 -n sen421 delete -f k8s/api-hpa.yaml
# Choose 1 for A or 3 for B, then wait for readiness and complete termination.
kubectl --context kind-sen421 -n sen421 scale deployment/sentiment-api --replicas=3
```

This return procedure is for an intentional switch of experiment mode; do
not execute it during the idle verification above.

## Validation and primary references

The supplied manifest was parsed locally. Server-side validation and actual
idle behavior must be checked on the development cluster; no local fixture
or simulated run constitutes Kubernetes runtime proof.

Official Kubernetes documentation consulted on 29 October 2026:

- [HPA algorithm, CPU utilization, metrics requirements and configurable behavior](https://kubernetes.io/docs/concepts/workloads/autoscaling/horizontal-pod-autoscale/)
- [HPA walkthrough, observation commands and status conditions](https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale-walkthrough/)
