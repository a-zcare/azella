FROM python:3.12-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /app
COPY core /build/core
COPY discord /build/discord
RUN python -m pip install --no-cache-dir --upgrade 'pip>=26.2.2,<27' && \
    python -m pip install --no-cache-dir /build/core /build/discord && rm -rf /build
CMD ["azella-discord"]
