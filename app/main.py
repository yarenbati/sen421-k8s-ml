"""SEN421 local ML API. Save as app/main.py and run one Uvicorn worker."""

import asyncio
import os
import socket
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from typing import Literal

os.environ["OMP_NUM_THREADS"] = "1"
os.environ["MKL_NUM_THREADS"] = "1"
os.environ["TOKENIZERS_PARALLELISM"] = "false"
os.environ["HF_HUB_OFFLINE"] = "1"

import torch
from fastapi import FastAPI, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator
from transformers import pipeline

torch.set_num_interop_threads(1)

MODEL_ID = "distilbert/distilbert-base-uncased-finetuned-sst-2-english"
MODEL_REVISION = "714eb0fa89d2f80546fda750413ed43d93601a13"
APP_VERSION = os.environ.get("APP_VERSION", "v1")
INSTANCE_ID = socket.gethostname()


class PredictInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    text: str = Field(strict=True, min_length=1, max_length=2000)

    @field_validator("text")
    @classmethod
    def reject_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text must contain a non-whitespace character")
        return value


class PredictOutput(BaseModel):
    label: Literal["POSITIVE", "NEGATIVE"]
    score: float = Field(ge=0, le=1)
    app_version: str
    model_revision: str


def load_classifier():
    # This function and every prediction run on the same dedicated worker thread.
    torch.set_num_threads(1)
    classifier = pipeline(
        "text-classification",
        model=MODEL_ID,
        revision=MODEL_REVISION,
        device="cpu",
        dtype=torch.float32,
        model_kwargs={"use_safetensors": True},
    )
    for _ in range(5):
        classifier("This film was surprisingly good.", truncation=True, max_length=128)
    return classifier


def infer(classifier, text: str):
    return classifier(text, truncation=True, max_length=128)[0]


@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.ready = False
    app.state.classifier = None
    pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="inference")
    app.state.pool = pool
    try:
        print("Loading and warming up the cached model...", flush=True)
        app.state.classifier = await asyncio.get_running_loop().run_in_executor(
            pool, load_classifier
        )
        app.state.ready = True
        print(f"Model ready: version={APP_VERSION}, instance={INSTANCE_ID}", flush=True)
        yield
    finally:
        app.state.ready = False
        pool.shutdown(wait=True, cancel_futures=True)
        app.state.classifier = None


app = FastAPI(title="SEN421 Sentiment API", version=APP_VERSION, lifespan=lifespan)


@app.get("/health")
async def health():
    return {"status": "ok", "app_version": APP_VERSION}


@app.get("/ready")
async def ready(request: Request):
    if not getattr(request.app.state, "ready", False):
        raise HTTPException(status_code=503, detail="Model is not ready")
    return {"status": "ready", "app_version": APP_VERSION}


@app.post("/predict", response_model=PredictOutput)
async def predict(payload: PredictInput, request: Request, response: Response):
    if not getattr(request.app.state, "ready", False):
        raise HTTPException(status_code=503, detail="Model is not ready")
    result = await asyncio.get_running_loop().run_in_executor(
        request.app.state.pool, infer, request.app.state.classifier, payload.text
    )
    response.headers["X-Pod-Name"] = INSTANCE_ID
    return PredictOutput(
        label=result["label"],
        score=result["score"],
        app_version=APP_VERSION,
        model_revision=MODEL_REVISION,
    )

