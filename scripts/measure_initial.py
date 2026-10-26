"""Preliminary Linux/WSL CPU measurements; not a Kubernetes load test.

The pipeline is created once. Initialization excludes Python/library imports.
Peak RSS covers the whole process, including imports and transient allocations.
"""

import json
import os
import resource
from statistics import median
from time import perf_counter

os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"

import torch

torch.set_num_threads(1)
torch.set_num_interop_threads(1)

from transformers import pipeline

MODEL_ID = "distilbert/distilbert-base-uncased-finetuned-sst-2-english"
MODEL_REVISION = "714eb0fa89d2f80546fda750413ed43d93601a13"
TEXT = "This film was surprisingly good."

started = perf_counter()
classifier = pipeline(
    "text-classification",
    model=MODEL_ID,
    revision=MODEL_REVISION,
    device="cpu",
    dtype=torch.float32,
    model_kwargs={"use_safetensors": True},
)
load_s = perf_counter() - started

started = perf_counter()
classifier(TEXT, truncation=True, max_length=128)
first_ms = (perf_counter() - started) * 1000

for _ in range(5):
    classifier(TEXT, truncation=True, max_length=128)

samples_ms = []
for _ in range(20):
    started = perf_counter()
    classifier(TEXT, truncation=True, max_length=128)
    samples_ms.append((perf_counter() - started) * 1000)

print(json.dumps({
    "model_id": MODEL_ID,
    "model_revision": MODEL_REVISION,
    "torch_threads": torch.get_num_threads(),
    "torch_interop_threads": torch.get_num_interop_threads(),
    "pipeline_load_from_cache_s": round(load_s, 3),
    "first_inference_ms": round(first_ms, 3),
    "extra_warmup_calls": 5,
    "measured_calls": len(samples_ms),
    "warm_inference_median_ms": round(median(samples_ms), 3),
    "warm_inference_max_ms": round(max(samples_ms), 3),
    "process_peak_rss_mib": round(
        resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024, 1
    ),
    "warm_samples_ms": [round(value, 3) for value in samples_ms],
}, indent=2))

