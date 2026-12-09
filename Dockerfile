FROM debian:bookworm-slim

# GNU toolchain (gcc + binutils: ar/nm/readelf/ld) is part of the image so
# the same container can build the samples and perform the relink checks.
ENV DEBIAN_FRONTEND=noninteractive \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    BUILD_ROOT=/samples/build \
    PACK_STAGE_DIR=/tmp/fw-pack-stage \
    MALLOC_ARENA_MAX=1

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        bash \
        gcc \
        g++ \
        binutils \
        make \
        python3 \
        python3-pip \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt /app/requirements.txt
RUN python3 -m pip install --break-system-packages --no-cache-dir \
        -r /app/requirements.txt

COPY service/app /app/app

EXPOSE 8000

HEALTHCHECK --interval=5s --timeout=5s --start-period=15s --retries=20 \
    CMD python3 -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/healthz', timeout=5).status == 200 else 1)"

CMD ["python3", "-m", "uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000"]
