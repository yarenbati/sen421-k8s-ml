# First Kubernetes API deployment

This checkpoint deploys one API replica on the already-created local cluster.
It uses the existing `sen421-ml:v1` image. No application source or model
revision is changed by this package. Real deployment and HTTP checks are to
be performed on the development machine; these are not final load experiments.

## Objects and traffic

| Object | Role |
| --- | --- |
| Namespace `sen421` | Groups the project's workloads and enforces the Restricted Pod Security profile at version v1.37. |
| Deployment `sentiment-api` | Declares one desired pod replica and its runtime settings. |
| Service `sentiment-api` | Selects API pods and exposes TCP NodePort 30080. |

Traffic enters through `127.0.0.1:8080`, mapped by the kind node container to
NodePort 30080, then reaches the selected pod's named `http` port, 8000.
The Service selector deliberately omits the application-version label so that
both versions can participate during later rolling updates.

## Apply, in order

Run from the project root in Ubuntu WSL2 with Docker Desktop running:

```bash
docker exec sen421-control-plane crictl images
kubectl --context kind-sen421 apply -f k8s/namespace.yaml
kubectl --context kind-sen421 apply -f k8s/api-deployment.yaml -f k8s/api-service.yaml
kubectl --context kind-sen421 -n sen421 rollout status deployment/sentiment-api --timeout=180s
kubectl --context kind-sen421 -n sen421 get deployment,service,pods
```

The image list should contain `sen421-ml:v1`. If it is missing, load it first
with `KIND_EXPERIMENTAL_PROVIDER=docker kind load docker-image sen421-ml:v1 --name sen421`.
`imagePullPolicy: Never` makes this deployment use the node's local image;
the kubelet will not pull this tag from a registry. Recreating the cluster
requires loading the image again.

These are initial baseline manifests. Reapplying the Deployment declares one
replica again; do not use it to reset a later scaling/HPA experiment without
following that experiment's reset protocol.

## Settings and their purpose

| Setting | Value and purpose |
| --- | --- |
| CPU request / limit | 1 / 1 CPU; quota and reservation are different concepts, and neither guarantees exclusive physical cores. |
| Memory request / limit | 1 GiB / 1536 MiB; an initial pilot choice informed by the observed 1022.7 MiB peak. Actual multi-pod headroom still needs measurement. |
| Startup probe | `/ready`, every 2 s, timeout 2 s, 60 consecutive failures allowed; roughly a 120 s startup allowance. |
| Readiness probe | `/ready`, every 2 s, timeout 2 s, failure threshold 3; controls eligibility for Service traffic. |
| Liveness probe | `/health`, every 10 s, timeout 2 s, failure threshold 3; persistent failures can cause a container restart. |
| Availability delay | `minReadySeconds: 5`; availability/rollout completion comes after pod readiness. |
| Rolling update | `maxSurge: 1`, `maxUnavailable: 0`; terminating-pod overlap can exceed a simple replicas-plus-surge count. |
| Shutdown | 30 s grace period including a 5 s preStop pause, intended to allow endpoint changes to propagate before shutdown. It does not prove zero request errors. |
| Security | UID/GID 10001, non-root, RuntimeDefault seccomp, no privilege escalation, all Linux capabilities dropped, read-only root filesystem, no mounted ServiceAccount token. |
| Temporary files | A writable, disk-backed `/tmp` emptyDir with a 64 MiB size limit. The model cache remains in the existing image. |

The startup probe defers readiness/liveness checks until startup succeeds.
While the application loads the model, its Uvicorn startup lifecycle may not
serve HTTP yet; connection refusal during startup is possible. The configured
probes allow time for this instead of claiming that startup always returns 503.

Restricted Pod Security admission and NetworkPolicy are separate mechanisms.
This checkpoint does not demonstrate traffic isolation or NetworkPolicy
enforcement. Probe behavior under sustained load also remains a pilot task.

## Functional checks

After rollout succeeds:

```bash
curl -sS --max-time 10 http://127.0.0.1:8080/ready
curl -sS --max-time 30 -i http://127.0.0.1:8080/predict -H 'Content-Type: application/json' -d '{"text":"I loved this movie."}'
```

Expect readiness status `ready`, HTTP 200 for prediction, a POSITIVE label,
`app_version` v1, the pinned model revision
`714eb0fa89d2f80546fda750413ed43d93601a13`, and an `X-Pod-Name` header matching
the pod listed by kubectl. Scores are functional outputs, not dataset accuracy.
These checks do not establish capacity, a p95 SLO, self-healing, or autoscaling.

To inspect a problem, retain the output of:

```bash
kubectl --context kind-sen421 -n sen421 get pods -o wide
kubectl --context kind-sen421 -n sen421 describe pods -l app.kubernetes.io/name=sentiment-api
kubectl --context kind-sen421 -n sen421 logs deployment/sentiment-api --tail=100
```

Inspect the reported cause before rebuilding images or changing limits. An
`ErrImageNeverPull` points to a missing local image. `CrashLoopBackOff` requires
the application logs; `Pending` requires scheduling events. Probe warnings
during the startup allowance are different from repeated container restarts.

## Evidence after verification

Preserve applied resource definitions, pod status and image IDs, startup logs,
HTTP response headers/body, and a screenshot from the actual environment.
Record a fresh timestamp and source state before the next commit. Then commit
these manifests and the verified evidence and push to the existing repository.
Personal presentation notes and the personal GitHub guide stay outside it.

## Official references

Accessed 27 October 2026:

- https://kubernetes.io/docs/concepts/workloads/controllers/deployment/
- https://kubernetes.io/docs/tasks/configure-pod-container/configure-liveness-readiness-startup-probes/
- https://kubernetes.io/docs/concepts/services-networking/service/
- https://kubernetes.io/docs/concepts/containers/images/
- https://kubernetes.io/docs/concepts/security/pod-security-standards/
- https://kind.sigs.k8s.io/docs/user/configuration/#nodeport-with-port-mappings
