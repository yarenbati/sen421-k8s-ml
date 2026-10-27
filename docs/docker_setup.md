# First Docker checkpoint: CPU sentiment inference

This setup extends the working application checkpoint `6cad259`. It uses the
existing `app/` directory and `requirements.snapshot.txt`; it does not replace
application code or the package snapshot.

## What the new files do

| File | Purpose |
| --- | --- |
| `Dockerfile` | Builds the Python environment, installs the CPU model runtime, bundles model files, and defines the API startup command. |
| `.dockerignore` | Restricts the build context to the files this image actually uses. |
| `scripts/cache_model.py` | Downloads the model at its exact revision into the image cache and checks the required files are present. |
| `docs/docker_setup.md` | Records the build, execution, and verification procedure. |

The base is the official `python:3.14.4-slim-bookworm` image. Its Python version
matches the current WSL environment. The container uses Debian Bookworm userland;
the WSL development distribution is Ubuntu. Record the actual container runtime
environment for experiments.

The CPU PyTorch wheel `2.14.0+cpu` is installed from the official PyTorch CPU
index with dependency installation deferred. The following pip invocation installs
the full snapshot from PyPI, including PyTorch's recorded dependencies. The
already installed, matching CPU wheel satisfies the snapshot's torch requirement.
`pip check` then validates the completed dependency graph. No GPU is required.

Model ID: `distilbert/distilbert-base-uncased-finetuned-sst-2-english`.

Model revision: `714eb0fa89d2f80546fda750413ed43d93601a13`.

The build downloads the model to `/opt/huggingface`. At runtime, `HF_HOME` points
to the same location and `HF_HUB_OFFLINE=1` restricts Hub access to cached files.
The build needs internet access for the base image, system and Python packages,
and model download. Runtime model loading uses the files bundled in the image.
Model loading and warmup still happen on each new application process.

The API runs as UID/GID `10001`, with one Uvicorn worker and the application's
existing single inference thread. Root owns the bundled model files, and they
are readable by the runtime user. The image sets no final Kubernetes resource
limits; those will be established and documented during the pilot.

## Build

Run from the project root in Ubuntu:

```bash
cd ~/projects/sen421-k8s-ml
docker build --progress=plain -t sen421-ml:v1 .
```

The trailing dot is the build context: the current project directory. The first
build downloads large packages and the model and can take several minutes.
Application-only changes reuse the earlier dependency and model layers when
Docker's cache is available.

## Run

After a successful build:

```bash
docker run --rm --name sen421-api \
  --cpus=1 --memory=1536m \
  -p 127.0.0.1:8080:8000 \
  sen421-ml:v1
```

This is an initial verification configuration. The 1 CPU quota and 1536 MiB
memory ceiling are provisional values, not measured capacity or a final pod
budget. Do not start several replicas before checking resource use.

The application listens on `0.0.0.0:8000` inside its container. Docker publishes
that port as `127.0.0.1:8080` on the host. A native WSL API on host port 8000 can
remain running, but final performance measurements must exclude that extra
process or explicitly account for it.

Keep this terminal open. In a second Ubuntu terminal:

```bash
curl -sS http://127.0.0.1:8080/health | python3 -m json.tool
curl -sS http://127.0.0.1:8080/ready | python3 -m json.tool
curl -sS http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  -d '{"text":"I loved this movie."}' | python3 -m json.tool
curl -sS http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' \
  -d '{"text":"I hated this movie."}' | python3 -m json.tool
curl -sS -i http://127.0.0.1:8080/predict \
  -H 'Content-Type: application/json' -d '{"text":""}'
```

Expected: health `ok`, readiness `ready`, positive and negative labels
respectively, and HTTP 422 for the blank input. Normal prediction responses
include application version `v1` and the pinned model revision. The response's
`X-Pod-Name` header contains the container hostname at this stage.

The interactive API documentation is at `http://localhost:8080/docs`.

## Verify and record the actual image

```bash
docker exec sen421-api id
docker exec sen421-api python --version
docker exec sen421-api python -c "import torch; print(torch.__version__, torch.version.cuda)"
docker exec sen421-api python -m pip check
docker image inspect sen421-ml:v1 --format '{{.Id}}'
docker stats --no-stream sen421-api
```

Expected runtime user: UID/GID 10001. Expected torch: `2.14.0+cpu`, CUDA `None`.
These `docker exec` checks start extra short-lived processes. Run them outside
latency and memory measurement windows. One `docker stats` sample is a snapshot,
not a measured peak or steady-state estimate. We will sample over startup and
load before deciding a memory budget. Docker's memory metric also differs from
the earlier Python process's peak RSS; keep their definitions separate.

To verify the bundled model with outbound networking disabled, first finish
the running API check and stop it, then run:

```bash
docker stop sen421-api
docker run --rm --network none sen421-ml:v1 \
  python -c "from app.main import load_classifier, infer; model=load_classifier(); print(infer(model, 'I loved this movie.'))"
```

This is a separate functional check, outside all performance runs. Success
means that this model prediction works with the image's own files and with
Docker networking disabled.

## Reproducibility checkpoint

Version-pinned Python packages and a model commit improve reproducibility, but
do not make every future rebuild bit-for-bit identical. Base image tags and
Debian package repositories can change. Before final experiments, record the
resolved base digest, final image ID, complete runtime configuration, and code
commit. Run each compared configuration using the same built image. Pin the
verified base digest in the Dockerfile when the pilot is frozen.

This package has been checked for source consistency and Python syntax. A
complete Docker build and real container execution still need verification on
the user's Docker Desktop installation. No performance or security scan result
is claimed by this setup file.

## Official references

- Python image: https://hub.docker.com/_/python
- Docker build practices: https://docs.docker.com/build/building/best-practices/
- Build context and ignore rules: https://docs.docker.com/build/concepts/context/
- PyTorch CPU wheels: https://download.pytorch.org/whl/cpu/torch/
- Hub downloads: https://huggingface.co/docs/huggingface_hub/guides/download
- Hub environment variables: https://huggingface.co/docs/huggingface_hub/package_reference/environment_variables
