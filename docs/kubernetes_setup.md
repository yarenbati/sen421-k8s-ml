# Local Kubernetes bootstrap

This checkpoint creates the local cluster before deploying the inference API.
Run commands in Ubuntu WSL2 with Docker Desktop running and Ubuntu integration
enabled. The existing project Git repository remains the source of truth.

## Versions and layout

- kind 0.33.0; kubectl 1.37.0.
- One node named `sen421-control-plane`; context `kind-sen421`.
- Kubernetes node image pinned to the digest published with kind 0.33.0:
  `kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5`.
- IPv4 networking; Kubernetes API bound to host loopback.
- The control-plane node will also host application pods. Several pod replicas
  can share one node; adding replicas here does not add physical machines.

## Traffic path reserved for the application

| Purpose | Host address | Kubernetes Service nodePort |
| --- | --- | --- |
| Direct API path for experiments | `127.0.0.1:8080` | `30080` |
| Future Nginx/demo path | `127.0.0.1:8081` | `30081` |

The Service manifests will be added in the next checkpoint. A port mapping by
itself does not deploy the application or create a Service. The Service
`nodePort` must equal the corresponding kind node `containerPort`. Comparative
load tests will use the direct API path consistently. Distribution across
replicas must still be demonstrated; a configuration file is not proof of it.

## Create the cluster

From the project root:

```bash
bash scripts/create_cluster.sh
```

The first run downloads the node image and can take several minutes. Creation
uses Docker explicitly. After bootstrap, before any application workload, the
script applies a total node-container CPU quota of 6 CPUs, a 6 GiB memory
ceiling, and no container swap. These are ceilings, not preallocated memory or
dedicated CPU cores. Cluster bootstrap time is not an experiment metric.

The previous Docker resource snapshot reported approximately 7.47 GiB visible
to Docker. The 6 GiB node budget is an initial pilot choice, leaving some room
outside the node for the Docker/WSL environment and host-side load generator.
Multi-pod startup and rolling-update overlap must still be checked under this
budget. The API's existing per-container limit is 1 CPU and 1536 MiB; Kubernetes
requests and limits will be specified in its Deployment in the next checkpoint.

The script waits for node readiness and kube-system pod readiness, then records
versions, limits, node capacity/allocatable, system pods, source hashes, commit,
and working-tree status under a fresh UTC timestamp in
`results/preliminary/kubernetes_bootstrap/`. Docker resource ceilings and
Kubernetes capacity/allocatable are separate values; inspect both.

The new setup files are initially untracked. The recorded commit may therefore
precede their first commit; their hashes and working-tree status retain that
distinction. No kubeconfig or authentication files are copied into the project.

## If creation stops

The script stops on a failed command. It does not delete a cluster or an
unrelated container. If the same cluster already exists, inspect it with:

```bash
kind get clusters
kubectl --context kind-sen421 get nodes
docker ps --filter name=sen421-control-plane
```

A failure after cluster creation can leave a cluster that needs inspection.
Preserve the error output and resolve the failed step before continuing. A port
8080/8081 conflict must also be resolved before creation. Successful bootstrap
does not demonstrate application recovery, autoscaling, or update behavior.

## Evidence and next work

Keep a screenshot of the successful node/pod checks alongside the raw text
records. After verification, commit the configuration, script, this guide, and
bootstrap evidence and push them to the existing GitHub repository. Personal
presentation notes and the personal GitHub guide remain outside this repository.

Next: load the existing API image, create its namespace/Deployment/NodePort
Service, verify readiness and inference, and test the multi-pod resource budget.
NetworkPolicy enforcement and security scanning have not been demonstrated by
this bootstrap; those checks belong to the subsequent security work.

## Official references

Accessed 27 October 2026:

- https://kind.sigs.k8s.io/docs/user/configuration/
- https://kind.sigs.k8s.io/docs/user/using-wsl2/
- https://github.com/kubernetes-sigs/kind/releases/tag/v0.33.0
- https://docs.docker.com/reference/cli/docker/container/update/
- https://docs.docker.com/engine/containers/resource_constraints/
