FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

WORKDIR /app

# Install pinned dependencies first so code changes don't invalidate this layer.
COPY requirements.txt pyproject.toml ./
RUN pip install -r requirements.txt

# The app reads fixtures/ and runbooks/ from the source tree, so install it editable.
COPY . .
RUN pip install --no-deps -e .

# Credentials are never baked in: pass them at run time with --env-file .env.
ENTRYPOINT ["python", "-m", "triage"]
CMD ["--help"]
