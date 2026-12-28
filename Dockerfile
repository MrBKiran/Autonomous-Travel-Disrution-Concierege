FROM python:3.12-slim
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY concierge ./concierge
RUN useradd --system app && mkdir /data && chown app /data
USER app
ENV HOST=0.0.0.0 PORT=8000 CONCIERGE_DB=/data/concierge.db PYTHONUNBUFFERED=1
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import os,urllib.request;urllib.request.urlopen(f\"http://127.0.0.1:{os.environ['PORT']}/healthz\")"
CMD ["python", "-m", "concierge"]
