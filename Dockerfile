FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg fonts-dejavu-core ca-certificates && rm -rf /var/lib/apt/lists/*
COPY pyproject.toml uv.lock ./
RUN pip install --no-cache-dir uv && uv sync --frozen --no-dev --no-install-project
COPY growthos ./growthos
COPY migrations ./migrations
COPY alembic.ini ./
RUN uv sync --frozen --no-dev && useradd --uid 10001 --create-home appuser && mkdir -p /app/var/assets && chown -R appuser:appuser /app/var
ENV PATH="/app/.venv/bin:$PATH"
USER appuser
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os, urllib.request, urllib.parse; host=urllib.parse.urlsplit(os.environ.get('GROWTHOS_PUBLIC_BASE_URL','http://localhost:8000')).netloc; request=urllib.request.Request('http://127.0.0.1:8000/health/ready',headers={'Host':host}); urllib.request.urlopen(request,timeout=3)"
CMD ["growthos","serve","--host","0.0.0.0"]
