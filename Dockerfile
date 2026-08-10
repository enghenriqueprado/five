# Single stage, slim Python 3.12, non-root.
# Cloud Run builds this straight from the GitHub repository integration, so
# nothing here assumes a local build context beyond the repo itself.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8080

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app

# Non-root. Cloud Run does not require it; running as root anyway is a habit
# worth not having.
RUN useradd --create-home --uid 10001 appuser
USER appuser

EXPOSE 8080

# Bind 0.0.0.0 on $PORT, defaulting to 8080. Shell form so $PORT expands.
CMD exec uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8080} --workers 1
