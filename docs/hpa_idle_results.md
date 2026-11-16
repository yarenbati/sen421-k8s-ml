# HPA installation and idle convergence checkpoint

Observed on 29 October 2026 in the development-machine terminal. This is an
operational setup check, separate from timed load and resilience experiments.
The actual HPA JSON and events should be retained with subsequent runtime
evidence; the transcript alone does not replace those files.

## Observed configuration and behavior

Server-side dry-run validation accepted `k8s/api-hpa.yaml`, then applying the
manifest created `HorizontalPodAutoscaler/sentiment-api` in namespace `sen421`.
It targeted Deployment `sentiment-api`, with minimum 1 and maximum 3 replicas,
a CPU utilization target of 60%, and the reviewed scaling behaviors.

The watch output showed the following progression:

| HPA age displayed by watch (s) | Displayed CPU target | Displayed replicas |
| ---: | --- | ---: |
| 0 | `0% / 60%` | 3 |
| 60 | `0% / 60%` | 3 |
| 75 | `0% / 60%` | 2 |
| 90 | `0% / 60%` | 2 |
| 105 | `0% / 60%` | 1 |

These are reported watch observations. The first row showing one replica at
age 105 s is not a precisely measured scale-down latency or proof that every
cycle must take that long. Controller timing, metrics, recommendations,
policies and pod lifecycle completion affect the observation.

The final pod list showed exactly one Ready Running pod with zero restarts:
`sentiment-api-6ddb479b9d-9n44n`. The HPA described one current and one desired
Deployment pod. Its events included successful rescaling to 2, followed by 1.

## CPU reading and conditions

The detailed CPU observation was `0% (3m) / 60%`. Three millicpu is 0.003 CPU,
or approximately 0.3% of the pod's 1-CPU request. Integer utilization display
can therefore read 0% while the process is using a small amount of CPU.
The configured target remains 600m CPU per pod on average for this workload.

| Condition | Observed status | Meaning in this checkpoint |
| --- | --- | --- |
| AbleToScale | True / ReadyForNewScale | Controller could evaluate the target scale. |
| ScalingActive | True / ValidMetricFound | CPU resource utilization was usable. |
| ScalingLimited | True / TooFewReplicas | The recommendation fell below minimum 1, so the minimum bounded scaling. |
| ScaledToZero | False / NotScaledToZero | The workload remained above zero, consistent with minimum 1. |

The conditions and events support successful CPU metric consumption and
idle convergence from three replicas to one. They do not yet demonstrate
load-triggered scale-up, meeting a latency target, cost savings or a final
configuration recommendation.

## Next evidence

The HPA-aware pilot records the actual idle state before starting bounded
load, follows new pod identities and HPA state, then observes return to a
stable one-pod idle state. Follow [hpa_pilot.md](hpa_pilot.md). Preserve a real
terminal screenshot of the watch or detailed HPA output for report evidence.
