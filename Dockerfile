# syntax=docker/dockerfile:1
#
# Backend image (FastAPI). Build context: the repository root.
#   runtime  - what `docker compose up` runs (default target)
#   test     - runtime + pytest + tests, used by `docker compose --profile test run backend-test`
#
# No secret is read or written at build time: configuration arrives as environment variables
# when the container starts (see compose.yaml).

ARG PYTHON_VERSION=3.12

FROM python:${PYTHON_VERSION}-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
# Fixed numeric ids so file ownership is predictable. No login shell, no home contents.
RUN groupadd --system --gid 10001 app \
 && useradd --system --uid 10001 --gid app --home-dir /app --shell /usr/sbin/nologin app
# Dependencies first, so this layer is reused until requirements.txt changes.
COPY requirements.txt ./
RUN pip install -r requirements.txt


FROM base AS runtime
COPY --chown=app:app app ./app
COPY --chown=app:app scripts ./scripts
COPY --chown=app:app knowledge ./knowledge
COPY --chown=app:app evaluation ./evaluation
# scripts/run_evaluation.py writes evaluation/reports/latest.json, which GET /evaluation/latest reads.
RUN mkdir -p evaluation/reports && chown app:app evaluation/reports
USER app
EXPOSE 8000
# Exec form: uvicorn is PID 1 and receives SIGTERM directly, so `docker stop` shuts it down cleanly.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]


FROM runtime AS test
USER root
COPY requirements-dev.txt pytest.ini ./
RUN pip install -r requirements-dev.txt
COPY --chown=app:app tests ./tests
# tests/test_n8n_workflows.py reads the exported workflow files.
COPY --chown=app:app n8n ./n8n
USER app
CMD ["pytest"]
