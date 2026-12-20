FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

WORKDIR /app
COPY app/ /app/

RUN groupadd -r -g 10003 duneseats \
    && useradd -r -u 10003 -g duneseats duneseats \
    && mkdir -p /data \
    && chown duneseats:duneseats /data \
    && chmod -R a+rX /app

USER duneseats
EXPOSE 8099

CMD ["python3", "/app/server.py"]
