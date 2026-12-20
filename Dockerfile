FROM python:3-alpine
COPY --from=ghcr.io/astral-sh/uv:0.10 /uv /bin/

WORKDIR /app

ENV UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src src
RUN uv sync --frozen --no-dev

CMD [ "/app/.venv/bin/hanetprobe", "config/probe.yaml" ]
