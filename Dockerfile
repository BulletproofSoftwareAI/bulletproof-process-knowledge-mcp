# Pinned by digest: the python:3.12-slim build of 2026-10-28 (Python 3.12.16, Debian 13).
# To move it, take the new index digest of the tag and check the build's date first.
FROM python:3.12-slim@sha256:aa943ce411423c7582288f18707ff66eddcbaeb510502d747a72aeb34f30d159

WORKDIR /app

# Hash-locked install (requirements.lock.txt, Python 3.12). Every dependency
# ships a wheel, so no compiler toolchain is needed in the image.
# OS packages are upgraded at build time so fixed Debian CVEs are picked up on
# every rebuild; pip/setuptools/wheel are brought current before the locked install.
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir --upgrade pip setuptools wheel

COPY requirements.lock.txt .
# pip is not needed at runtime. Removing it also removes the dependencies it
# vendors (pip/_vendor/vendor.txt pins urllib3, msgpack, setuptools versions
# that image scanners report as HIGH even in the newest pip release).
RUN pip install --no-cache-dir --require-hashes --only-binary :all: -r requirements.lock.txt \
    && python -m pip uninstall -y pip

# Non-root runtime user (created after root-requiring pip step)
RUN useradd --create-home --uid 10001 appuser
ENV HF_HOME=/home/appuser/.cache/huggingface
ENV FASTEMBED_CACHE_PATH=/home/appuser/.cache/fastembed

# Pre-download the embedding model as the runtime user so the cache is readable
# without root and the first request doesn't hang. Same model the server and
# ingest.py use by default (EMBEDDING_MODEL).
USER appuser
RUN python -c "from fastembed import TextEmbedding; TextEmbedding(model_name='sentence-transformers/all-MiniLM-L6-v2')"

COPY --chown=appuser:appuser server.py /app/server.py
# Root-owned, so the service user cannot rewrite the manifest it checks against:
# `python -I /app/fetch_model.py --verify "$EMBEDDING_MODEL_DIR"` (docs/ADMINISTRATOR.md).
COPY fetch_model.py model-manifest.json /app/

ENV PYTHONUNBUFFERED=1
ENV QDRANT_URL=http://qdrant:6333

CMD ["python", "/app/server.py"]
