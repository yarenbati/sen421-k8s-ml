# syntax=docker/dockerfile:1
FROM python:3.14.4-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    OMP_NUM_THREADS=1 \
    MKL_NUM_THREADS=1 \
    TOKENIZERS_PARALLELISM=false \
    HF_HOME=/opt/huggingface \
    APP_VERSION=v1

WORKDIR /app

# CPU wheels need the OpenMP and C++ runtimes on this minimal base image.
RUN apt-get update \
    && apt-get install -y --no-install-recommends libgomp1 libstdc++6 \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 appuser \
    && useradd --uid 10001 --gid 10001 --create-home appuser

COPY requirements.snapshot.txt ./requirements.snapshot.txt

# Install the CPU wheel from its official index, then resolve the complete
# recorded environment against PyPI. pip check runs after both steps finish.
RUN python -m pip install --no-cache-dir --index-url https://pypi.org/simple "pip==26.2.1" \
    && python -m pip install --no-cache-dir --no-deps \
       --index-url https://download.pytorch.org/whl/cpu "torch==2.14.0+cpu" \
    && python -m pip install --no-cache-dir \
       --index-url https://pypi.org/simple -r requirements.snapshot.txt \
    && python -m pip check

COPY scripts/cache_model.py ./scripts/cache_model.py

# Populate the exact cache location used at runtime. No host cache is copied.
RUN python scripts/cache_model.py \
    && rm -rf /opt/huggingface/xet \
    && chmod -R a+rX /opt/huggingface

COPY app/ ./app/

# These variables take effect in the final runtime environment.
ENV HF_HUB_OFFLINE=1

USER 10001:10001
EXPOSE 8000

# A container must listen on its network interface for published ports to work.
CMD ["python", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1"]
