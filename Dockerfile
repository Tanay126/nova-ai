FROM python:3.12-slim
COPY --from=ghcr.io/astral-sh/uv:latest /uv /usr/local/bin/uv
WORKDIR /srv/nova
COPY pyproject.toml uv.lock* ./
RUN uv sync --no-dev --no-install-project
COPY . .
# The memory page is never on in the image (and the app also refuses it inside any container).
ENV NOVA_LOCAL_UI=0
EXPOSE 8000
# 0.0.0.0 inside the container so a published port reaches it; publish to this machine only:
#   docker run -p 127.0.0.1:8000:8000 nova
CMD ["uv", "run", "--no-dev", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
