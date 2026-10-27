# Three-replica routing pilot

Recorded on 27 October 2026 from the actual WSL2 development environment.
This is a functional scaling checkpoint, kept separate from the final
comparative load experiments.

## Environment and procedure

- Source checkpoint: `8685a71` (Kubernetes API deployment and smoke checks).
- Context / namespace: `kind-sen421` / `sen421`.
- Deployment: `sentiment-api`; local image tag: `sen421-ml:v1`.
- Model revision: `714eb0fa89d2f80546fda750413ed43d93601a13`.
- One kind node, `sen421-control-plane`, capped at 6 CPUs and 6 GiB RAM.
- Each API container requests 1 CPU and 1 GiB RAM; limits are 1 CPU and
  1536 MiB RAM. These settings were unchanged when scaling from one to three.
- Request path: host `127.0.0.1:8080` to kind NodePort `30080`, through the
  `sentiment-api` Service to API port `8000`.

The operator manually set the desired replica count to three and waited for
rollout completion. The following pod snapshot showed three Running, Ready
pods, each with zero container restarts. This was manual horizontal scaling;
an HPA was not used.

The baseline manifest still declares one replica. The live count of three
comes from `kubectl scale`; the captured resource JSON records the live state.
Reapplying the baseline Deployment can reset the desired count to one.

## Observed results

Sixty sequential POST requests used the same body,
`{"text":"I loved this movie."}`. Each request used a separate curl process
and the header `Connection: close`. Response headers were retained; response
bodies were discarded for this routing check.

| Pod | Responses identified by `X-Pod-Name` |
| --- | ---: |
| `sentiment-api-6ddb479b9d-5h6pd` | 19 |
| `sentiment-api-6ddb479b9d-gxwps` | 26 |
| `sentiment-api-6ddb479b9d-xm4cp` | 15 |
| Total | 60 |

All three listed pods served requests. The operator reported no curl failure
message. The raw header file retains the HTTP status lines for verification.
This small sample establishes routing to all three replicas for this client
connection pattern; it does not require equal request counts.

Before these requests, a Docker CLI snapshot of the whole kind node reported
`2.098 GiB / 6 GiB` memory use (34.96%) and CPU 29.04%. This includes cluster
components as well as the API pods. It is a single rounded observation, not
a per-pod measurement, a peak, or a controlled idle measurement. Docker CLI
memory on Linux subtracts inactive file cache; it is not the raw cgroup charge
against the memory limit.

## Reproduce the routing check

Run in Ubuntu WSL2 from the project root after cluster creation, image loading,
and application deployment. There should be no HPA managing the Deployment.

```bash
kubectl --context kind-sen421 -n sen421 scale deployment/sentiment-api --replicas=3
kubectl --context kind-sen421 -n sen421 rollout status deployment/sentiment-api --timeout=180s
kubectl --context kind-sen421 -n sen421 get pods -o wide
```

Continue only after successful rollout and three Ready API pods. Create a
new evidence directory and capture the state before sending requests:

```bash
scale_record_dir="results/preliminary/kubernetes_scale/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$scale_record_dir"
kubectl --context kind-sen421 -n sen421 get deployment,service,pods -o json > "$scale_record_dir/resources.json"
kubectl --context kind-sen421 -n sen421 get endpointslices -l kubernetes.io/service-name=sentiment-api -o json > "$scale_record_dir/endpointslices.json"
docker stats --no-stream sen421-control-plane | tee "$scale_record_dir/node_stats_snapshot.txt"
git rev-parse HEAD > "$scale_record_dir/source_commit.txt"

for pilot_request in {1..60}; do
  if ! curl -fsS --max-time 30 \
    -H 'Content-Type: application/json' \
    -H 'Connection: close' \
    -d '{"text":"I loved this movie."}' \
    -D - -o /dev/null \
    http://127.0.0.1:8080/predict \
    >> "$scale_record_dir/response_headers.txt"; then
    echo "Request failed; routing check stopped."
    break
  fi
done

awk 'tolower($1) == "x-pod-name:" {gsub("\r", "", $2); print $2}' \
  "$scale_record_dir/response_headers.txt" \
  | sort | uniq -c | tee "$scale_record_dir/pod_request_counts.txt"
awk '/^HTTP\// {print $2}' "$scale_record_dir/response_headers.txt" \
  | sort | uniq -c | tee "$scale_record_dir/http_status_counts.txt"
kubectl --context kind-sen421 -n sen421 get pods -o json > "$scale_record_dir/pods_after_requests.json"
kubectl --context kind-sen421 -n sen421 get pods -o wide | tee "$scale_record_dir/pods_after_requests.txt"
```

Retain incomplete or failed sessions as such. Sixty HTTP 200 responses and
headers attributable to all three Ready pods are the expected functional
outcome. Counts and pod names will vary in a new run. Do not replace observed
data with the example results above. Preserve raw HTTP headers unchanged.

## Scope and next checks

- This pilot has one short text, one sequential client, and one routing sample.
  It does not measure throughput improvement, p95 under concurrency, or an SLO.
- Three replicas share one machine and one capped node. Their combined resource
  budget is larger than that of one replica.
- Validate sustained load, node and pod memory, CPU throttling, readiness, and
  restart/OOM events before freezing the final experiment protocol.
- Test additional startup and rolling-update capacity. Four steady pods alone
  would not prove rollout safety: terminating pods may overlap with new pods
  beyond replicas plus maxSurge.
- Metrics Server, HPA, recovery and version-update experiments remain later
  milestones. Keep the final load generator's connection policy consistent
  across A, B and C, and check routing again under that policy.

## Official references

Accessed 27 October 2026:

- [Deployment scaling and rollout semantics](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/)
- [Services and NodePort](https://kubernetes.io/docs/concepts/services-networking/service/)
- [Docker CLI statistics and memory accounting](https://docs.docker.com/reference/cli/docker/container/stats/)
