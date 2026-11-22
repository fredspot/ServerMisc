FROM python:3.12-slim

WORKDIR /app
COPY app/ /app/
RUN pip install --no-cache-dir segno==1.6.6 \
    && useradd -r -u 10002 gatekeeper \
    && mkdir -p /data && chown gatekeeper /data \
    && chmod -R a+rX /app
USER gatekeeper
ENV PYTHONUNBUFFERED=1
CMD ["python", "/app/server.py"]
