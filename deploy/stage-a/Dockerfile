FROM python:3.11-alpine3.24@sha256:7fbad8e4652eae0186429a6f26cf5b23e27e8c6fd7ac4d0cfd7a6988cdeea1e1

WORKDIR /app
ARG PIP_DEFAULT_TIMEOUT=120
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
COPY deploy/stage-a/requirements.txt /tmp/requirements.txt
RUN python -m pip install --no-cache-dir --only-binary=:all: --require-hashes -r /tmp/requirements.txt \
    && rm /tmp/requirements.txt \
    && python -m pip uninstall -y pip setuptools \
    && rm -rf /usr/local/lib/python3.11/ensurepip
RUN apk add --no-cache \
    busybox=1.37.0-r32 \
    busybox-binsh=1.37.0-r32 \
    krb5-libs=1.22.3-r0 \
    libcrypto3=3.5.10-r0 \
    libssl3=3.5.10-r0 \
    ssl_client=1.37.0-r32
COPY scripts/__init__.py scripts/build_alert_packaging_consultation.py scripts/run_alert_consultation_stage_a.py scripts/stage_a_azure_blob.py ./scripts/
COPY docs/project/alert-packaging-consultation/ ./docs/project/alert-packaging-consultation/
USER 65532:65532
ENTRYPOINT ["python", "-m", "scripts.run_alert_consultation_stage_a"]
CMD ["azure"]
