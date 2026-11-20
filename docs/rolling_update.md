# Rolling update measurement

Protocol: rolling-update-3. This is a separate experiment from the six-user
load comparison and from the controlled container-stop study.

## Scope fixed before the pilot

Three fixed API replicas start with v1. HPA is disabled. The strategy is
RollingUpdate with maxSurge=1, maxUnavailable=0, minReadySeconds=5 and
progressDeadlineSeconds=180. Nginx and its Service routing remain in place.

The v2 image changes release metadata. Its filesystem layers, application
code, cached model and package environment are the same as v1. This experiment
measures a versioned rollout; it does not evaluate a new model or changed
prediction algorithm. Both images are loaded into kind before observation.
Image building, loading and preparation are outside the timed window.

Each repetition first scales the API to zero, waits for deletion, restores
the v1 template while at zero, then creates three fresh v1 Pods. The existing
case-B baseline must pass against the original experiment reference. That
reference and the earlier experiment implementations are not replaced.
An initial preparation problem prevents the update from being requested.

## Roles and order

The CLI requires either --pilot or --main. Pilots are stored under
results/experiments/rolling_update/pilots and never become main repetitions.
One engineering pilot is reviewed before the main sequence U1, U2, U3.

The earliest measurement-eligible main attempt fills each slot. Service
errors and a censored rollout are retained outcomes, including when a later
attempt could be faster. An additional attempt needs a recorded reason and
the preceding attempt record. Repeating the exact command reads the existing
record without repeating preparation or updating the Deployment.

The first accepted main repetition freezes source hashes, release image
identities, node limits and initial Deployment/Service specifications for
subsequent main repetitions. Changes after the pilot are permitted before
the first main repetition; diagnostic pilot records are retained.

## Observation and request policy

Observation lasts 300 seconds. At approximately 60 seconds the controller
rechecks the original Pod identities, zero restart counts, readiness, healthy
completed probes, HPA absence, Nginx identity and unchanged controls.

One JSON Patch then changes the image, literal APP_VERSION environment
variable and version label in the Pod template together. Atomic tests of
the Deployment UID and complete prior spec guard against concurrent edits.
The replica count stays three. A server dry run is recorded in preparation.
The actual patch is attempted once and is not retried after an ambiguous
command failure. Acknowledgement, returned generation and spec are checked.

Durations use time.perf_counter in the same controller process. The update
origin is sampled immediately before the patch command is requested; it
includes CLI/API request overhead. Patch acknowledgement time is recorded
separately. Epoch timestamps are audit data. A wall/monotonic divergence over
one second makes the attempt unsuitable for the main measurement comparison.
Its evidence is retained without assigning a cause to the clock discrepancy.

The client sends the existing workload text through 127.0.0.1:8081.
There is one scheduled slot per second, at most one in-flight request and
a two-second socket timeout. Delayed slots are skipped and counted without
catch-up bursts. This is not a guaranteed one-request-per-second arrival
stream and is not the six-user Locust load experiment.

Raw HTTP status, backend header, response JSON and timings are retained.
Final validation maps each observed backend name to its Pod release; an old
v1 backend returning v1 and a new v2 backend returning v2 are both valid
during transition. Unexpected status, backend, version, label, model revision
or score is recorded as a failed probe. The local CRI image IDs are frozen
separately from Docker IDs. Before preparation, configuration blobs are read
from the containerd k8s.io content store and their SHA256, filesystem DiffIDs
and APP_VERSION are checked.

Observed Pod image IDs can contain an import repository alias that CRI
inspecti does not recognize. Their exact SHA256 content addresses are read
locally with ctr content get. For a runnable manifest, config.digest must
equal the frozen CRI node image ID; the configuration blob's own SHA256,
descriptor size, filesystem DiffIDs and APP_VERSION are also checked.
Direct configuration addresses undergo the same configuration checks.
Unsupported content, missing blobs or mismatches remain measurement issues.
There is no tag-only fallback or assumed identity equivalence.

An imported reference can address an OCI index that points to another index
and then to platform-specific image manifests. The verifier follows a
content-addressed path through these indexes. Every retrieved object's
SHA256 and every followed descriptor's byte size and content type are
checked. A successful indexed path must include the frozen Docker image ID
and end at the frozen CRI configuration digest, with matching DiffIDs and
APP_VERSION. The correct branch is selected by these identities, not by
assuming the first child is the application image. Other platforms and
attestations need not represent the running container; examined nonmatching
branches are recorded. Traversal is limited to eight descriptor edges and
32 metadata objects. This verifies the matching release path, not every
artifact in an index.

The rolling-update-1 pilot is retained with its original failed alias lookup
checks. A separate read-only image audit can verify its captured references
using the content chain. It writes a new analysis record and checks original
artifact hashes without changing the pilot's summary, eligibility or role.
This audit neither repeats the rollout nor promotes a pilot to a main run.

Resource snapshots include Deployment, Service, HPA, Pod and ReplicaSet
objects approximately every second. Snapshots are sequential API reads,
not an atomic cluster snapshot. Pod ownership is checked through ReplicaSets.
Observation gaps over five seconds, failed collections, changed controls,
unresolved release images or broken probe accounting are measurement issues.
Initial readiness/identity problems block injection. Later API readiness
losses, container restarts and request failures remain experimental outcomes.

## Separate time measurements

All event times are first observations, with uncertainty from the polling
interval and API collection delay. No Kubernetes epoch timestamp is
subtracted from the local monotonic clock.

1. First three v2 Pods Ready: three non-terminating v2 API Pods are Running
   and Ready with reported container/image identities; no non-terminating
   v1 Pod remains.
2. Primary update time: the three-v2-Ready condition holds and the Deployment
   has observed the acknowledged generation, with updatedReplicas=3,
   replicas=3, availableReplicas=3 and no unavailable replica.
3. Old Pod object removal: every initial Pod UID and every v1 Pod object is
   absent, including terminating objects.
4. Stable completion: the completion condition persists across observations
   for ten seconds; larger observation gaps or a false condition restart
   the streak. Streak start and confirmation are reported separately.

The primary update time uses the first completion observation; later
readiness losses are still reported. A ten-second hold does not retroactively
change that first observation. If completion is not observed within
180 seconds after the update origin, its time is null and right-censored
at 180 seconds. This is a retained outcome, not a reason to choose a faster
attempt. Old-object removal and stability are also evaluated within this
same limit. The fixed observation continues to 300 seconds.

Deployment availability incorporates minReadySeconds and differs from Pod
readiness. Terminating Pods are counted separately: maxSurge=1 is not a rule
that at most four Pod objects can exist. Observed object and non-terminating
counts are both reported; an object-count peak above four alone does not
invalidate a run.

## Results and interpretation

Report each repetition, then the mean and sample standard deviation of
the three primary update times when none is censored. When a repetition is
censored, report its limit and individual observations without silently
averaging only successful repetitions.

Probe summaries cover the full observation, the pre-update period, all
post-update probes and the first 180 seconds after the update. A request is
assigned by its start time; a final in-flight request may finish after the
observation. Successful-only latency is accompanied by error counts and
skipped slots. Failure fractions describe these probes, not continuous-time
availability. Zero probe errors do not prove interruption-free service.

This workload uses cached images, a release metadata change, local kind,
three replicas and light sequential probes. Results should not be described
as production rollout performance or a high-load deployment comparison.

## Evidence and references

Each manifest links preparation, baseline, image identities, node limits,
source hashes, dry-run and actual patch evidence, raw resource observations,
raw probes, evaluated probes, summaries and post-run logs/events. Summary
and core artifact hashes are recorded. Post-collection problems are listed
separately from timed measurement issues.

Official references, accessed 2026-11-20:

- Kubernetes, Deployments:
  https://kubernetes.io/docs/concepts/workloads/controllers/deployment/
- Kubernetes, kubectl patch:
  https://kubernetes.io/docs/reference/kubectl/generated/kubectl_patch/
- Python 3.14, time:
  https://docs.python.org/3.14/library/time.html
- Open Container Initiative, image manifest:
  https://github.com/opencontainers/image-spec/blob/main/manifest.md
- Open Container Initiative, image index and content descriptors:
  https://github.com/opencontainers/image-spec/blob/main/image-index.md
  https://github.com/opencontainers/image-spec/blob/main/descriptor.md
- containerd, content command implementation:
  https://github.com/containerd/containerd/blob/main/cmd/ctr/commands/content/content.go

Installation/testing and starting a real pilot are separate steps.
