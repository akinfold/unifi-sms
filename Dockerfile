FROM golang:1.27-alpine@sha256:8a75a689dd0c842764e6df05ff6d8a06fd2c2824f3668352f747bef28e6b39fa AS modem-bridge
WORKDIR /build
COPY modem/qmi_bridge/main.go modem/qmi_bridge/main_test.go ./
RUN go test -timeout 30s main.go main_test.go
RUN CGO_ENABLED=0 GOOS=linux GOARCH=mips GOMIPS=softfloat go build -trimpath -ldflags="-s -w" -o /qmi-bridge-mips main.go

FROM python:3.14-slim@sha256:35caba83af2fe6da9a5d922f9b0156f21d1246a48278c58a08bd253303ba42e8

LABEL org.opencontainers.image.source="https://github.com/akinfold/unifi-sms" \
      org.opencontainers.image.description="Read, archive, and send SMS with a UniFi LTE Pro on a NAS or Docker host." \
      org.opencontainers.image.licenses="MIT"
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 DATA_DIR=/data
WORKDIR /app
COPY requirements-runtime.lock.txt .
RUN pip install --no-cache-dir --require-hashes --only-binary=:all: -r requirements-runtime.lock.txt && useradd --uid 10001 --create-home sms && mkdir /data && chown sms:sms /data
COPY --chown=sms:sms . .
COPY --from=modem-bridge /qmi-bridge-mips /app/modem/qmi_bridge/qmi-bridge-mips
RUN DATA_DIR=/tmp/build-data python manage.py collectstatic --noinput && rm -rf /tmp/build-data
USER sms
VOLUME ["/data"]
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=30s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/healthz/', timeout=3)" || exit 1
ENTRYPOINT ["python", "docker_entrypoint.py"]
