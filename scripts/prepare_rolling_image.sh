#!/usr/bin/env bash
(
  set -euo pipefail
  cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.."

  mkdir -p results/preliminary/rolling_update_setup
  rollout_setup_dir=$(mktemp -d \
    "results/preliminary/rolling_update_setup/$(date -u +%Y%m%dT%H%M%SZ)-XXXXXX")

  echo "Hazırlık kaydı: $rollout_setup_dir"
  git rev-parse HEAD > "$rollout_setup_dir/source_commit.txt"
  sha256sum scripts/prepare_rolling_image.sh app/main.py \
    > "$rollout_setup_dir/source_hashes.txt"

  kubectl --context kind-sen421 --request-timeout=15s \
    -n sen421 get deployment/sentiment-api -o json \
    > "$rollout_setup_dir/deployment_before.json"

  kubectl --context kind-sen421 --request-timeout=15s \
    -n sen421 get service/sentiment-api -o json \
    > "$rollout_setup_dir/service_before.json"

  docker image inspect sen421-ml:v1 \
    > "$rollout_setup_dir/v1_image.json"

  python3 - "$rollout_setup_dir" <<'PY'
import json
from pathlib import Path
import sys

record = Path(sys.argv[1])
image = json.loads((record / "v1_image.json").read_text())[0]
assert image["Id"] == (
    "sha256:0889c73ba3d309a8b80fa13d4bf861490f9eae91889bd4fd4881832758c4fd4c"
), "v1 imaj kimliği önceki kayıttan farklı; hazırlık durduruldu."

recipe = (
    "FROM sen421-ml:v1\n"
    "ENV APP_VERSION=v2\n"
    'LABEL org.opencontainers.image.version="v2"\n'
)
path = Path("Dockerfile.rollout-v2")
if path.exists():
    assert path.read_text() == recipe, "Mevcut Dockerfile.rollout-v2 farklı."
else:
    path.write_text(recipe, encoding="utf-8")
(record / "Dockerfile.rollout-v2").write_text(recipe, encoding="utf-8")
PY

  if ! docker image inspect sen421-ml:v2 >/dev/null 2>&1; then
    docker build --pull=false --network=none --progress=plain \
      -t sen421-ml:v2 - < Dockerfile.rollout-v2 \
      2>&1 | tee "$rollout_setup_dir/build.log"
  fi

  docker image inspect sen421-ml:v2 \
    > "$rollout_setup_dir/v2_image.json"

  python3 - "$rollout_setup_dir" <<'PY'
import json
from pathlib import Path
import sys

record = Path(sys.argv[1])
v1 = json.loads((record / "v1_image.json").read_text())[0]
v2 = json.loads((record / "v2_image.json").read_text())[0]
assert v1["Id"] != v2["Id"], "İki sürümün imaj kimliği aynı."
assert v1["RootFS"]["Layers"] == v2["RootFS"]["Layers"], "Dosya katmanları farklı."
for key in ("Os", "Architecture"):
    assert v1[key] == v2[key], key
for key in set(v1["Config"]) | set(v2["Config"]):
    if key not in ("Env", "Labels"):
        assert v1["Config"].get(key) == v2["Config"].get(key), key
env1 = dict(item.split("=", 1) for item in v1["Config"]["Env"])
env2 = dict(item.split("=", 1) for item in v2["Config"]["Env"])
assert env1["APP_VERSION"] == "v1"
assert env2 == {**env1, "APP_VERSION": "v2"}, "Ortam ayarları beklenenden farklı."
print("İmaj katmanları ve başlangıç ayarları doğrulandı.", flush=True)
PY

  docker run --rm -i --network=none \
    --cpus=1 --memory=1536m --memory-swap=1536m \
    --read-only --cap-drop=ALL \
    --security-opt=no-new-privileges:true \
    --tmpfs /tmp:rw,size=64m,mode=1777 \
    sen421-ml:v2 python - <<'PY' 2>&1 | tee "$rollout_setup_dir/smoke_v2.log"
import hashlib
import json
import math
from pathlib import Path
import app.main as api

assert api.APP_VERSION == "v2"
assert api.MODEL_ID == "distilbert/distilbert-base-uncased-finetuned-sst-2-english"
assert api.MODEL_REVISION == "714eb0fa89d2f80546fda750413ed43d93601a13"
source_sha = hashlib.sha256(Path(api.__file__).read_bytes()).hexdigest()
assert source_sha == "053e85f5e7957d5b448370b6e5b0c23c30f6e0bad729d33fd5ad85597d4ea8bd"
prediction = api.infer(api.load_classifier(), "This film was surprisingly good. " * 30)
assert prediction["label"] == "POSITIVE"
score = float(prediction["score"])
assert math.isfinite(score) and 0 <= score <= 1
print("\nSEN421_SMOKE_JSON=" + json.dumps({
    "app_version": api.APP_VERSION,
    "model_revision": api.MODEL_REVISION,
    "source_sha256": source_sha,
    "label": prediction["label"],
    "score": score,
}), flush=True)
PY

  kind load docker-image sen421-ml:v2 --name sen421 \
    2>&1 | tee "$rollout_setup_dir/kind_load.log"

  docker exec sen421-control-plane crictl images -o json \
    > "$rollout_setup_dir/node_images.json"

  kubectl --context kind-sen421 --request-timeout=15s \
    -n sen421 get deployment/sentiment-api -o json \
    > "$rollout_setup_dir/deployment_after.json"

  python3 - "$rollout_setup_dir" <<'PY'
import json
from pathlib import Path
import sys

record = Path(sys.argv[1])
before = json.loads((record / "deployment_before.json").read_text())
after = json.loads((record / "deployment_after.json").read_text())
assert before["metadata"]["uid"] == after["metadata"]["uid"]
assert before["spec"] == after["spec"], "Hazırlık sırasında Deployment ayarları değişmiş."
images = json.loads((record / "node_images.json").read_text())["images"]
matches = [item for item in images if set(item.get("repoTags", [])) & {
    "sen421-ml:v2", "docker.io/library/sen421-ml:v2"
}]
assert len(matches) == 1, "v2 imajı node üzerinde tekil olarak bulunamadı."
v1 = json.loads((record / "v1_image.json").read_text())[0]
v2 = json.loads((record / "v2_image.json").read_text())[0]
service = json.loads((record / "service_before.json").read_text())
container = next(c for c in after["spec"]["template"]["spec"]["containers"]
                 if c["name"] == "api")
summary = {
    "setup_complete": True,
    "v1_docker_image_id": v1["Id"],
    "v2_docker_image_id": v2["Id"],
    "v2_node_image_id": matches[0]["id"],
    "current_replicas": after["spec"]["replicas"],
    "current_api_image": container["image"],
    "service_selector": service["spec"]["selector"],
}
(record / "setup_summary.json").write_text(
    json.dumps(summary, indent=2) + "\n", encoding="utf-8"
)
print(json.dumps(summary, indent=2))
print("v2 imajı kind üzerinde hazır; hazırlık kontrolleri geçti.")
PY

  rollout_setup_paths=(
    scripts/prepare_rolling_image.sh
    Dockerfile.rollout-v2
    "$rollout_setup_dir"
  )
  git add -- "${rollout_setup_paths[@]}"
  git --no-pager diff --cached --check -- \
    scripts/prepare_rolling_image.sh Dockerfile.rollout-v2

  if ! git diff --cached --quiet -- "${rollout_setup_paths[@]}"; then
    git commit --quiet \
      -m "Prepare cached v2 image for rolling update experiment" \
      -- "${rollout_setup_paths[@]}"
  fi

  git push
  git status -sb
)
