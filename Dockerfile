FROM ghcr.io/astral-sh/uv:0.9.9 AS uv
FROM python:3.12.12-slim-bookworm
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /code
ENV PATH="/code/.venv/bin:$PATH" HF_HOME=/cache HF_HUB_DISABLE_XET=1
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev
COPY . .
