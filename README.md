# CPU Sentiment API · Kubernetes Experiments

A CPU-based sentiment inference API with a Docker baseline and recorded
resource measurements. This SEN421 project investigates how fixed replication
and Kubernetes autoscaling affect latency, resource use, recovery, and updates.

**Current milestone:** the local API, Docker image, and three-repeat preliminary
resource profile have been verified. Kubernetes deployment and comparative
experiments are the next milestone.

## Project question

For a fixed machine budget and a latency target selected during the pilot,
which deployment configuration best balances successful request throughput,
resource consumption, and recovery behavior, and why?

The planned configurations are one fixed replica, three fixed replicas, and
an HPA configuration with one to three replicas. All will use the same
per-pod settings and request path. Three fixed replicas have a larger total
application resource budget than one replica; this will be reported explicitly.

## Implemented

- FastAPI endpoints: `POST /predict`, `GET /health`, and `GET /ready`.
- A pretrained English DistilBERT sentiment classifier, pinned to a model commit.
- One-time model initialization and warm-up per application process.
- One Uvicorn worker and a dedicated single-worker inference executor.
- Explicit PyTorch thread settings and CPU-only execution.
- Input validation and application/model version fields in prediction responses.
- A Docker image that caches model files at build time and runs as UID/GID 10001.
- A host-side profiler that preserves request logs, Docker statistics, cgroup
  counters, startup observations, configuration, and per-run validation results.

The model is pretrained; training and model-accuracy evaluation are outside
the current implementation.

## Run locally with Docker

Use Docker Desktop with Ubuntu WSL integration on the development machine.
Run from the project root:

```bash
docker build --progress=plain -t sen421-ml:v1 .
docker run --rm --name sen421-api --cpus=1 --memory=1536m --memory-swap=1536m -p 127.0.0.1:8080:8000 sen421-ml:v1
```

The build downloads dependencies and the pinned public model. Inference uses
the cached model with `HF_HUB_OFFLINE=1`. The run command above disables
container swap, matching the later resource profile; the earlier interactive
smoke test did not explicitly set this swap option.

From a second Ubuntu terminal:

```bash
curl -sS http://127.0.0.1:8080/ready
curl -sS http://127.0.0.1:8080/predict -H 'Content-Type: application/json' -d '{"text":"I loved this movie."}'
```

The example returns a sentiment label, score, application version, and model
revision. The score is a model output, not a measured dataset accuracy.

For the preliminary profile, stop the interactive API and run:

```bash
docker stop sen421-api
python3 scripts/profile_container.py
```

The profiler uses only the host Python standard library and Docker CLI. See
[the Docker setup](docs/docker_setup.md) and
[the profiling protocol](docs/container_profile.md) for details.

## Recorded preliminary results

One container at a time, 1 CPU quota, 1536 MiB memory limit, swap disabled,
4 closed-loop clients, 30 seconds of load per repeat, and one fixed longer
input truncated to at most 128 tokens by the application.

| Repeat | Start command to ready (s) | Maximum Docker memory sample during load (MiB) | Lifetime cgroup memory peak (MiB) | Requests | Errors |
| --- | ---: | ---: | ---: | ---: | ---: |
| 1 | 8.1683 | 398.8 | 1022.7 | 226 | 0 |
| 2 | 5.5355 | 349.8 | 351.7 | 223 | 0 |
| 3 | 5.0231 | 350.8 | 353.9 | 221 | 0 |

All three repeats passed the profiler checks: **670 requests and zero request
errors**, with no recorded OOM events. Startup mean and sample standard
deviation were **6.2423 s and 1.6875 s**.

Docker CLI memory and lifetime cgroup peak have different accounting and
sampling semantics. The first repeat's higher peak is retained; its exact
cause remains unresolved. These are preliminary single-container observations,
not Kubernetes capacity, availability, or autoscaling results.

Read [the measurement record](docs/preliminary_results.md) for definitions,
evidence paths, and limitations.

## Next experiments

- Deploy the API on a local kind cluster with resource limits and probes.
- Validate multi-pod memory headroom and traffic distribution through a NodePort.
- Compare one fixed replica, three fixed replicas, and HPA with one to three replicas.
- Measure container restart and pod replacement as separate failure experiments.
- Measure rolling-update behavior and readiness effects.
- Repeat final experiments and report latency distributions, errors, resources,
  and recovery/update durations.
- Document security checks, managed-service shared responsibility, limitations,
  and a separately labeled cloud cost estimate.

## Implementation references

| Item | Recorded value |
| --- | --- |
| Host Python | 3.14.4 in Ubuntu WSL2 |
| PyTorch | 2.14.0+cpu |
| Transformers | 5.20.1 |
| FastAPI / Uvicorn | 0.143.5 / 0.54.0 |
| Model | `distilbert/distilbert-base-uncased-finetuned-sst-2-english` |
| Model revision | `714eb0fa89d2f80546fda750413ed43d93601a13` |

The dependency snapshot records package versions. The model revision and
observed image ID support traceability; they do not make future image rebuilds
bit-for-bit identical.

## Learning and presentation notes

- [Turkish progress and presentation notes](docs/presentation_notes_tr.md)
- [GitHub and portfolio workflow](docs/github_portfolio_tr.md)

AI assistance was used in preparing code, troubleshooting, and documentation.
The recorded Docker/model runs were executed on the developer's own machine.
The course submission should describe the actual scope of AI assistance.

