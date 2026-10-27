#!/usr/bin/env bash
set -euo pipefail

project_root="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$project_root"
context="kind-sen421"
node="sen421-control-plane"
manifest_dir="k8s/metrics-server"

for required_command in kubectl docker python3 git sha256sum; do
  command -v "$required_command" >/dev/null || {
    echo "Missing command: $required_command" >&2
    exit 1
  }
done

# Every cluster operation names the intended local context explicitly.
kube=(kubectl --context "$context" --request-timeout=20s)
"${kube[@]}" get node "$node" >/dev/null
docker inspect "$node" >/dev/null
sha256sum --check "$manifest_dir/upstream/components-v0.9.0.yaml.sha256"

mkdir -p results/preliminary/metrics_server
record_dir="$(mktemp -d "results/preliminary/metrics_server/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")"
printf '%s\n' '{"complete":false}' > "$record_dir/status.json"
echo "Results: $record_dir"

on_error() {
  local exit_code="$?"
  trap - ERR
  set +e
  "${kube[@]}" -n kube-system describe pods -l k8s-app=metrics-server > "$record_dir/failure_describe.txt" 2>&1
  "${kube[@]}" -n kube-system logs deployment/metrics-server --tail=100 --timestamps > "$record_dir/failure_logs.txt" 2>&1
  "${kube[@]}" describe apiservice v1beta1.metrics.k8s.io > "$record_dir/failure_apiservice.txt" 2>&1
  echo "Setup incomplete. Evidence retained: $record_dir" >&2
  exit "$exit_code"
}
trap on_error ERR

git rev-parse HEAD > "$record_dir/source_commit.txt"
git status --short > "$record_dir/source_status.txt"
sha256sum scripts/install_metrics_server.sh "$manifest_dir/kustomization.yaml" "$manifest_dir/upstream/components-v0.9.0.yaml" > "$record_dir/source_hashes.txt"
kubectl version --client -o json > "$record_dir/client_version.json"
docker inspect "$node" --format 'NanoCpus={{.HostConfig.NanoCpus}} MemoryBytes={{.HostConfig.Memory}} MemorySwapBytes={{.HostConfig.MemorySwap}}' > "$record_dir/node_container_limits.txt"

kubectl kustomize "$manifest_dir" > "$record_dir/applied_manifest.yaml"
"${kube[@]}" apply --dry-run=server -f "$record_dir/applied_manifest.yaml" > "$record_dir/server_dry_run.txt" 2> "$record_dir/server_dry_run_stderr.txt"
"${kube[@]}" apply -f "$record_dir/applied_manifest.yaml" | tee "$record_dir/apply.txt"
kubectl --context "$context" --request-timeout=250s -n kube-system rollout status deployment/metrics-server --timeout=240s | tee "$record_dir/rollout.txt"
kubectl --context "$context" --request-timeout=130s wait --for=condition=Available apiservice/v1beta1.metrics.k8s.io --timeout=120s | tee "$record_dir/availability.txt"

# A successful API registration alone does not prove every API pod has data.
metrics_complete=false
for attempt in {1..24}; do
  echo "Checking API pod metrics ($attempt/24)..."
  if "${kube[@]}" -n sen421 get pods -l app.kubernetes.io/name=sentiment-api -o json > "$record_dir/api_pods.json" 2> "$record_dir/api_pods_stderr.txt" \
    && "${kube[@]}" get --raw /apis/metrics.k8s.io/v1beta1/namespaces/sen421/pods > "$record_dir/pod_metrics.json" 2> "$record_dir/pod_metrics_stderr.txt" \
    && python3 - "$record_dir/api_pods.json" "$record_dir/pod_metrics.json" > "$record_dir/metrics_check.txt" 2>&1 <<'PY'
import json
import sys

with open(sys.argv[1], encoding="utf-8") as handle:
    pods = json.load(handle)["items"]
with open(sys.argv[2], encoding="utf-8") as handle:
    metrics = json.load(handle)["items"]
pods = [pod for pod in pods if not pod["metadata"].get("deletionTimestamp")]
if not pods:
    sys.exit("No sentiment API pods found; deploy the API first.")
by_name = {item["metadata"]["name"]: item for item in metrics}
for pod in pods:
    name = pod["metadata"]["name"]
    ready = any(c.get("type") == "Ready" and c.get("status") == "True"
                for c in pod.get("status", {}).get("conditions", []))
    if not ready:
        sys.exit(f"API pod is not Ready: {name}")
    item = by_name.get(name, {})
    api = next((c for c in item.get("containers", []) if c.get("name") == "api"), {})
    usage = api.get("usage", {})
    if not all((item.get("timestamp"), item.get("window"), usage.get("cpu"), usage.get("memory"))):
        sys.exit(f"API pod metrics not populated: {name}")
print(f"CPU and memory data available for all {len(pods)} Ready API pods.")
PY
  then
    metrics_complete=true
    break
  fi
  if (( attempt < 24 )); then
    sleep 5
  fi
done

if [[ "$metrics_complete" != true ]]; then
  cat "$record_dir/metrics_check.txt" 2>/dev/null || true
  echo "API pod metrics check did not complete." >&2
  false
fi

"${kube[@]}" get --raw /apis/metrics.k8s.io/v1beta1/nodes > "$record_dir/node_metrics.json"
"${kube[@]}" get nodes -o json > "$record_dir/nodes.json"
"${kube[@]}" -n kube-system get deployment/metrics-server -o json > "$record_dir/metrics_server_deployment.json"
"${kube[@]}" -n kube-system get pods -l k8s-app=metrics-server -o json > "$record_dir/metrics_server_pods.json"
"${kube[@]}" get apiservice v1beta1.metrics.k8s.io -o json > "$record_dir/apiservice.json"
"${kube[@]}" -n kube-system logs deployment/metrics-server --tail=100 --timestamps > "$record_dir/metrics_server.log"
"${kube[@]}" -n sen421 top pods --containers | tee "$record_dir/top_api_pods.txt"
"${kube[@]}" top nodes | tee "$record_dir/top_nodes.txt"
"${kube[@]}" -n sen421 get pods -o wide | tee "$record_dir/api_pods_after.txt"
docker stats --no-stream "$node" > "$record_dir/node_stats_snapshot.txt"
printf '%s\n' '{"complete":true,"metrics_server_version":"v0.9.0","context":"kind-sen421","metrics_api":"metrics.k8s.io/v1beta1"}' > "$record_dir/status.json"
cat "$record_dir/metrics_check.txt"
echo "Metrics Server setup verified. Evidence: $record_dir"
