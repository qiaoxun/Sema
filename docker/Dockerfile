FROM python:3.12-slim AS builder
WORKDIR /app
COPY pyproject.toml ./
COPY src ./src
RUN pip install --no-cache-dir --prefix=/install .

FROM python:3.12-slim
RUN useradd --create-home --uid 10001 appuser
WORKDIR /app
COPY --from=builder /install /usr/local
# This repository has no Alembic migration tree; runtime migrations are not bundled.
USER appuser
EXPOSE 8000
CMD ["uvicorn", "semantic_layer.main:app", "--host", "0.0.0.0", "--port", "8000"]
