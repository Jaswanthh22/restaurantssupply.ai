FROM python:3.12-slim
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 PORT=8000 APP_ENV=production DB_PATH=/data/restaurantsupply.db
WORKDIR /srv
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt && useradd --system app && mkdir /data && chown app /data
COPY app ./app
COPY static ./static
USER app
VOLUME /data
HEALTHCHECK --interval=30s --timeout=5s CMD python -c "import os,urllib.request as u; u.urlopen('http://127.0.0.1:'+os.environ['PORT']+'/api/health')"
# One worker: the circuit breaker, budget reservations and rate limits are held in process.
CMD ["sh", "-c", "exec uvicorn app.api:app --host 0.0.0.0 --port ${PORT} --workers 1 --proxy-headers"]
