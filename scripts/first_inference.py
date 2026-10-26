import os

os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"

import torch

torch.set_num_threads(1)
torch.set_num_interop_threads(1)

from transformers import pipeline

MODEL_ID = "distilbert/distilbert-base-uncased-finetuned-sst-2-english"
MODEL_REVISION = "714eb0fa89d2f80546fda750413ed43d93601a13"

print("Loading model; the first run downloads its files...", flush=True)
classifier = pipeline(
    "text-classification",
    model=MODEL_ID,
    revision=MODEL_REVISION,
    device="cpu",
    dtype=torch.float32,
    model_kwargs={"use_safetensors": True},
)

print("Model revision:", MODEL_REVISION)
print("PyTorch threads:", torch.get_num_threads())
print("PyTorch inter-op threads:", torch.get_num_interop_threads())

for text in ["I loved this movie.", "I hated this movie."]:
    result = classifier(text, truncation=True, max_length=128)[0]
    print(f"{text} => {result['label']} (score={result['score']:.4f})")
