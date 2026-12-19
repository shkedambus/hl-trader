FROM python:3.12-slim AS base

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

COPY pyproject.toml .
COPY src/ src/

FROM base AS checks
RUN python -m pip install --no-cache-dir '.[dev]'
COPY tests/ tests/

FROM base AS runtime
RUN python -m pip install --no-cache-dir .
ENTRYPOINT ["hl-trader"]
CMD ["--help"]
