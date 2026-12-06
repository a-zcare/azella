FROM python:3.15-slim
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_DISABLE_PIP_VERSION_CHECK=1
ARG AZELLA_EXTRAS="studio,documents,gemini"
WORKDIR /app
RUN case ",${AZELLA_EXTRAS}," in *,studio,*) apt-get update && apt-get install -y --no-install-recommends postgresql-client && rm -rf /var/lib/apt/lists/* ;; esac
COPY core /build/core
COPY telegram /build/telegram
RUN package=/build/telegram && if [ -n "$AZELLA_EXTRAS" ]; then package="$package[$AZELLA_EXTRAS]"; fi && \
    python -m pip install --no-cache-dir --upgrade 'pip>=26.2.2,<27' && \
    python -m pip install --no-cache-dir /build/core "$package" && rm -rf /build
CMD ["python", "-m", "azella.main"]
