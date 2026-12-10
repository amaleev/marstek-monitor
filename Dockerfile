FROM python:3.13-slim-bookworm@sha256:f0fa218d5b06f9b9235024fa061cde2cb141f726de52134471053d2d9b5324a3

LABEL org.opencontainers.image.title="Marstek Monitor" \
      org.opencontainers.image.version="0.13.2"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    MARSTEK_DB=/data/telemetry.sqlite3 \
    MARSTEK_WEB_HOST=0.0.0.0 \
    MARSTEK_WEB_PORT=8080

RUN groupadd --gid 10001 monitor \
    && useradd --uid 10001 --gid 10001 --no-create-home monitor \
    && install -d -o monitor -g monitor /data

WORKDIR /app
COPY *.py ./
COPY static/ ./static/

USER monitor:monitor
EXPOSE 8080
CMD ["python", "server.py"]
