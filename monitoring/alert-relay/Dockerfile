FROM python:3.12-slim

WORKDIR /app
COPY relay.py /app/relay.py

RUN useradd -r -u 10001 relay
USER relay
CMD ["python", "-u", "/app/relay.py"]
