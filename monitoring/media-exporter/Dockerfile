FROM python:3.12-slim

RUN apt-get update \
    && apt-get install -y --no-install-recommends iputils-ping \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir prometheus-client==0.22.1

WORKDIR /app
COPY exporter.py /app/exporter.py

USER root
CMD ["python", "-u", "/app/exporter.py"]
