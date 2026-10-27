"""Download the pinned model into HF_HOME while building the Docker image."""

from pathlib import Path

from huggingface_hub import snapshot_download

MODEL_ID = "distilbert/distilbert-base-uncased-finetuned-sst-2-english"
MODEL_REVISION = "714eb0fa89d2f80546fda750413ed43d93601a13"

REQUIRED_FILES = (
    "config.json",
    "model.safetensors",
    "tokenizer_config.json",
    "vocab.txt",
)


def main() -> None:
    print(f"Downloading model revision {MODEL_REVISION} into the image...", flush=True)
    snapshot = Path(
        snapshot_download(
            repo_id=MODEL_ID,
            revision=MODEL_REVISION,
            allow_patterns=[
                *REQUIRED_FILES,
                "tokenizer.json",
                "special_tokens_map.json",
                "README.md",
                "LICENSE",
                "LICENSE.txt",
            ],
            max_workers=2,
        )
    )
    missing = [name for name in REQUIRED_FILES if not (snapshot / name).is_file()]
    if missing:
        raise RuntimeError(f"Required model files are missing: {missing}")
    print(f"Pinned model files cached: {snapshot}", flush=True)


if __name__ == "__main__":
    main()
