FROM python:3.12-alpine

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY llm_pacer ./llm_pacer
RUN pip install --no-cache-dir . && adduser -D -H pacer

USER pacer
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=3s --start-period=5s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/_pacer/health', timeout=2)"

ENTRYPOINT ["llm-pacer", "serve", "--host", "0.0.0.0", "--port", "8787"]
