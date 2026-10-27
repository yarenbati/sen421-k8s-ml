#!/usr/bin/env bash
set -euo pipefail

PROJECT_DIR="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$PROJECT_DIR"

for tool in docker kind kubectl git; do
    if ! command -v "$tool" >/dev/null 2>&1; then
        printf 'Required tool is not installed: %s\n' "$tool" >&2
        exit 1
    fi
done

docker info >/dev/null
kind version
kubectl version --client

# kind refuses an existing cluster of the same name. Never delete it here.
# The explicit provider makes the Docker resource budget apply consistently.
KIND_EXPERIMENTAL_PROVIDER=docker kind create cluster \
    --name sen421 --config k8s/kind-config.yaml --wait 180s

# Apply the whole-node budget before deploying the application or testing it.
# These are CPU-time and memory ceilings, not dedicated physical resources.
docker update --cpus=6 --memory=6g --memory-swap=6g sen421-control-plane

kubectl --context kind-sen421 wait \
    --for=condition=Ready node/sen421-control-plane --timeout=120s
kubectl --context kind-sen421 wait \
    --for=condition=Ready pod --all --namespace kube-system --timeout=180s

EVIDENCE_DIR="results/preliminary/kubernetes_bootstrap/$(date -u +%Y%m%dT%H%M%SZ)"
mkdir -p "$EVIDENCE_DIR"
kind version > "$EVIDENCE_DIR/kind_version.txt"
kubectl --context kind-sen421 version --output=json > "$EVIDENCE_DIR/kubernetes_version.json"
docker info --format '{{json .NCPU}} {{json .MemTotal}}' > "$EVIDENCE_DIR/docker_cpu_count_memory_bytes.txt"
docker inspect sen421-control-plane \
    --format 'Image={{.Image}} NanoCpus={{.HostConfig.NanoCpus}} MemoryBytes={{.HostConfig.Memory}} MemorySwapBytes={{.HostConfig.MemorySwap}}' \
    | tee "$EVIDENCE_DIR/node_container_limits.txt"
kubectl --context kind-sen421 get nodes --output=wide | tee "$EVIDENCE_DIR/nodes.txt"
kubectl --context kind-sen421 get nodes --output=json > "$EVIDENCE_DIR/nodes.json"
kubectl --context kind-sen421 get pods --all-namespaces --output=wide | tee "$EVIDENCE_DIR/system_pods.txt"
git rev-parse HEAD > "$EVIDENCE_DIR/source_commit.txt"
git status --porcelain > "$EVIDENCE_DIR/source_status.txt"
sha256sum k8s/kind-config.yaml scripts/create_cluster.sh > "$EVIDENCE_DIR/source_hashes.txt"

printf '\nCluster checks completed. Evidence: %s\n' "$EVIDENCE_DIR"
