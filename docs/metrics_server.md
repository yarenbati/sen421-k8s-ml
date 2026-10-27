# Metrics Server for the local kind lab

This step adds the Kubernetes resource-metrics pipeline to `kind-sen421`.
Metrics Server supplies CPU and memory data to `kubectl top` and, later, HPA.
Installing it does not create an HPA or change the desired API replica count.

## Pinned inputs

| Setting | Value |
| --- | --- |
| Kubernetes cluster | kind v0.33.0, Kubernetes v1.37.0 |
| Metrics Server | v0.9.0, upstream release manifest |
| Published compatibility | Metrics Server 0.9.x: Kubernetes 1.34+ |
| Namespace / Deployment | `kube-system` / `metrics-server` |
| Metrics API in this release | `metrics.k8s.io/v1beta1` |
| Metrics Server replicas | One, the upstream default |
| Scrape resolution | 15 seconds, as set in the release manifest |
| CPU request / limit | 100m / 500m |
| Memory request / limit | 200Mi / 300Mi |
| API workload settings | Unchanged by this installer |

The upstream YAML is vendored with its checksum, source, and license under
`k8s/metrics-server/upstream/`. The image uses the version tag v0.9.0; the
running pod's resolved image ID is retained in the runtime evidence. The
Kustomize patch adds a local TLS setting and explicit resource limits while
retaining the upstream requests and other arguments. Resource limits are an
initial lab choice; check the Metrics Server's own logs/status if it fails.

## Local TLS settings

The patch adds `--kubelet-insecure-tls` for this disposable kind lab. It keeps
HTTPS but skips validation of the kubelet's serving certificate, which can
otherwise prevent scraping local kind nodes. Upstream documents this flag
for testing only. Use a trusted CA and valid kubelet serving certificates in
a production setup instead.

There are two separate TLS connections. The unmodified release manifest also
sets the APIService's `insecureSkipTLSVerify: true` for the apiserver-to-Metrics
Server connection. The local patch flag concerns Metrics Server-to-kubelet.
These are separate from the sentiment API's workload security settings.

All installer cluster commands explicitly use `--context kind-sen421`; the
script checks that `sen421-control-plane` exists before applying anything.
It applies only the rendered Metrics Server resources. It does not apply the
whole `k8s/` directory or change the API Deployment, model image, or node caps.

## Install and capture evidence

With Docker Desktop and the existing cluster running, use Ubuntu WSL2:

```bash
cd ~/projects/sen421-k8s-ml
bash scripts/install_metrics_server.sh
```

The script needs kubectl, Docker CLI, Python 3, Git and sha256sum, which are
already used by this project. Python uses only its standard library. Kubectl
includes the Kustomize renderer, so no separate Kustomize or Helm installation
is required. The first image pull needs registry access.

The installer checks the vendored checksum, renders the local patch, runs
server-side dry-run validation, and applies the rendered YAML. It waits for
Deployment rollout and APIService availability. It then retries until every
non-terminating API pod is Ready and has CPU/memory data with a timestamp and
window in the Metrics API. Registration alone is not treated as sufficient.

Results are written under
`results/preliminary/metrics_server/<UTC-timestamp>-<unique-suffix>/`.
`status.json` becomes `complete: true` only after all checks and evidence
collection finish. An incomplete attempt is retained for diagnosis. Re-running
the installer reapplies the same desired Metrics Server configuration and
creates a new evidence directory.

The final terminal output includes per-container API usage, node usage, API
pod state, and the evidence path. Preserve a screenshot from the actual
environment for the report's evidence requirement.

## Read the output

For an example CPU reading of `250m`, the unit is millicores: this is 0.25 CPU
over the metric's measurement window. With the API's 1-CPU request, this would
correspond to approximately 25% utilization for CPU-request-based HPA. This
is an illustrative conversion, not a measured project result.

Memory is a working-set estimate at the sample timestamp. It is not a lifetime
peak, process RSS, or the exact cgroup charge used for enforcing the memory
limit. Retain raw cgroup memory events/peaks in later capacity experiments.
CPU data is averaged over the `window` in the raw response; it is not a
millisecond-resolution trace. The installer retains raw responses so their
timestamps, windows, units, and pod identities can be inspected.

Use absolute CPU and memory quantities for the pilot. A nested kind node's
advertised Capacity/Allocatable, and percentages calculated from them, may
differ from the outer Docker container's enforced 6-CPU / 6-GiB ceilings.
`nodes.json` and `node_container_limits.txt` record both descriptions. A
working-set percentage is not proof that startup or rollout peaks fit.

Metrics Server is the autoscaling data source and a useful pilot check. It
is not a historical monitoring database or an exact peak profiler. Later
experiments must separately retain load-generator response metrics, replica
events and resource evidence. Keep collection settings fixed across A/B/C.

## Evidence and follow-up

The session includes the rendered manifest, source commit/status/hashes,
kubectl version, server dry-run output, apply/rollout/API availability output,
raw pod/node metrics, API pod state, Metrics Server Deployment/pod image IDs,
APIService configuration, Metrics Server logs, CLI tables, and a node snapshot.
The source commit can predate the installer commit; source hashes identify
the exact script and manifests used in that session.

After successful verification, commit the new setup files and their evidence.
Keep personal presentation notes and the personal GitHub guide outside the
repository. Next perform concurrent-load and rollout-capacity pilots before
freezing the final A/B/C protocol and enabling HPA experiments.

## If setup does not complete

Use the evidence directory printed by the script. Inspect `status.json`,
`failure_describe.txt`, `failure_logs.txt`, `failure_apiservice.txt`, and the
latest metrics-check output. A failed server dry run has its own stderr file.
For live inspection:

```bash
kubectl --context kind-sen421 -n kube-system get pods -l k8s-app=metrics-server
kubectl --context kind-sen421 -n kube-system logs deployment/metrics-server --tail=100
kubectl --context kind-sen421 get apiservice v1beta1.metrics.k8s.io
```

The manifest/patch, rendered output and shell control flow can be checked
without a running cluster. Runtime success must be established on the real
development machine from the installer's successful output and saved data.

## Official references

Accessed 27 October 2026:

- [Metrics Server project and compatibility](https://github.com/kubernetes-sigs/metrics-server)
- [Release v0.9.0](https://github.com/kubernetes-sigs/metrics-server/releases/tag/v0.9.0)
- [Metrics Server TLS configuration](https://github.com/kubernetes-sigs/metrics-server/blob/master/FAQ.md)
- [Kubernetes resource-metrics pipeline and metric definitions](https://kubernetes.io/docs/tasks/debug/debug-cluster/resource-metrics-pipeline/)
- [kubectl top](https://kubernetes.io/docs/reference/kubectl/generated/kubectl_top/)
