FROM python:3.13-slim
COPY --from=ghcr.io/astral-sh/uv:0.9 /uv /bin/uv
WORKDIR /srv
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-dev --no-install-project
COPY app ./app
RUN useradd -r bulksplit && mkdir /data && chown bulksplit /data
USER bulksplit
ENV DB_PATH=/data/bulksplit.db PATH="/srv/.venv/bin:$PATH"
VOLUME /data
EXPOSE 8000
HEALTHCHECK CMD python -c "import urllib.request as u;u.urlopen('http://127.0.0.1:8000/sante')"
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
