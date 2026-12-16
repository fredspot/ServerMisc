FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends \
        mkvtoolnix \
        ffmpeg \
    && rm -rf /var/lib/apt/lists/*

RUN pip install --no-cache-dir lingua-language-detector==2.0.2

WORKDIR /app
COPY sanitize.py webhook.py /app/
RUN mkdir -p /state && chown -R 1000:1000 /app /state

EXPOSE 9878
CMD ["python3", "/app/webhook.py"]
