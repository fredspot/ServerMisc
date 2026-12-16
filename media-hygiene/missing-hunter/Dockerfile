FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN mkdir -p /app /state && chown -R 1000:1000 /app /state

WORKDIR /app
COPY --chown=1000:1000 hunter.py /app/hunter.py

USER 1000:1000
EXPOSE 9879
CMD ["python3", "/app/hunter.py"]
