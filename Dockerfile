# syntax=docker/dockerfile:1.7
FROM python:3.12-slim AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PIP_DEFAULT_TIMEOUT=120 \
    PIP_RETRIES=8

WORKDIR /app

RUN addgroup --system botuser && adduser --system --ingroup botuser botuser

COPY requirements.txt .
# Keep this isolated from application source so Docker reuses the dependency
# layer until requirements.txt changes. The cache mount is BuildKit-only and
# never becomes part of the image, while retries handle transient PyPI/CDN
# timeouts during cold builds.
RUN --mount=type=cache,target=/root/.cache/pip \
    python -m pip install --retries="${PIP_RETRIES}" --timeout="${PIP_DEFAULT_TIMEOUT}" -r requirements.txt

COPY --chown=botuser:botuser . .
USER botuser

EXPOSE 3978

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:3978/health', timeout=3)" || exit 1

CMD ["uvicorn", "src.main:app", "--host", "0.0.0.0", "--port", "3978"]
