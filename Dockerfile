FROM python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
    SHIXI_DATA_DIR=/app/data

WORKDIR /app
COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt \
    && python -m playwright install --with-deps chromium \
    && useradd --create-home --uid 10001 runner \
    && mkdir -p /app/data \
    && chown -R runner:runner /app
COPY --chown=runner:runner opener.py ./
USER runner
ENTRYPOINT ["python", "opener.py"]
