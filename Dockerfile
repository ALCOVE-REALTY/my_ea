# Alcove Ops EA - built by the Employee Deploy Platform from this Dockerfile as-is.
FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PORT=8080 DATA_DIR=/data
WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py cli.py ./
COPY ea/ ./ea/

# appuser 10001 = what the platform chowns persistent storage (/data) to.
RUN useradd --uid 10001 --create-home appuser && mkdir -p /data && chown appuser /data
USER appuser

# ONE gunicorn worker on purpose: the event queue, the poll loop and the
# per-sender rate limits live in this process. Threads give concurrency.
# EDP sets SCRIPT_NAME=/p/<slug> at runtime, but its proxy has already stripped
# that prefix; gunicorn would then reject every request ("does not start with
# SCRIPT_NAME") with a 500. The app never needs it (EA_PUBLIC_URL has the full
# public address), so drop it.
CMD ["sh", "-c", "unset SCRIPT_NAME; exec gunicorn --bind 0.0.0.0:${PORT} --workers 1 --threads 8 --timeout 120 --access-logfile - app:app"]
