FROM python:3.13-slim AS build
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project --compile-bytecode
COPY app ./app
RUN python -m compileall -q app

# Image finale : ni uv, ni pip. L'application ne peut rien modifier en dehors de /data.
FROM python:3.13-slim
RUN pip uninstall -qy pip --root-user-action=ignore \
 && useradd -r -u 999 bulksplit && install -d -o bulksplit -m 700 /data
WORKDIR /srv
COPY --from=build /srv /srv
USER bulksplit
ENV DB_PATH=/data/bulksplit.db PATH="/srv/.venv/bin:$PATH" PYTHONDONTWRITEBYTECODE=1
VOLUME /data
EXPOSE 8000
HEALTHCHECK --start-period=20s --start-interval=2s --timeout=10s \
  CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8000/sante',timeout=8)"
# Pas de journal des visites : les adresses contiennent les liens personnels.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log", "--no-server-header", \
     "--limit-concurrency", "200", "--timeout-keep-alive", "100"]
