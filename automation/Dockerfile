# Azella Automation: API, console, task worker and scheduler.
# Build from the repository root: docker build -f automation/Dockerfile .
FROM python:3.15-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1 \
    AZELLA_HOME=/data AZELLA_AUTOMATION_HOST=0.0.0.0 AZELLA_AUTOMATION_PORT=8765
# Optional OCR for scanned documents (adds ~60 MB): --build-arg AZELLA_OCR=1
ARG AZELLA_OCR=0
RUN if [ "$AZELLA_OCR" = "1" ]; then apt-get update && apt-get install -y --no-install-recommends \
        tesseract-ocr tesseract-ocr-eng tesseract-ocr-rus tesseract-ocr-lav && rm -rf /var/lib/apt/lists/*; fi
COPY installer /build/installer
COPY modules /build/modules
COPY integrations /build/integrations
COPY automation /build/automation
RUN python -m pip install --no-cache-dir --upgrade 'pip>=26.2.2,<27' && \
    python -m pip install --no-cache-dir /build/installer '/build/modules[security,documents]' /build/integrations \
        '/build/automation[integrations,documents]' && python -m pip check && rm -rf /build && \
    useradd --system --uid 10001 --home-dir /data azella && mkdir -p /data && chown azella /data
USER azella
WORKDIR /data
VOLUME ["/data"]
EXPOSE 8765
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8765/healthz', timeout=4).status == 200 else 1)"
STOPSIGNAL SIGTERM
CMD ["azella-automation", "serve"]
