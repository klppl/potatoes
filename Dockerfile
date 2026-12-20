# Build Netflix's standalone vmaf CLI (with built-in vmaf_v0.6.1 model) so keep-quality
# encodes can verify VMAF without replacing Debian's ffmpeg or its VAAPI/NVENC drivers.
FROM python:3.13-slim AS vmaf-builder

ARG VMAF_VERSION=v3.2.1
ARG VMAF_SHA256=5df7386911bc15fd1ca783132528748d219768ae4fc5f8e0b61184f041648092
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates curl g++ gcc meson nasm ninja-build xxd \
 && rm -rf /var/lib/apt/lists/* \
 && curl -fsSL "https://github.com/Netflix/vmaf/archive/refs/tags/${VMAF_VERSION}.tar.gz" -o /tmp/vmaf.tar.gz \
 && echo "${VMAF_SHA256}  /tmp/vmaf.tar.gz" | sha256sum -c - \
 && mkdir /tmp/vmaf && tar -xzf /tmp/vmaf.tar.gz -C /tmp/vmaf --strip-components=1 \
 && meson setup /tmp/vmaf/libvmaf/build /tmp/vmaf/libvmaf \
    --buildtype=release \
    --default-library=static \
    -Dbuilt_in_models=true \
    -Denable_tests=false \
    -Denable_docs=false \
 && ninja -C /tmp/vmaf/libvmaf/build tools/vmaf \
 && strip /tmp/vmaf/libvmaf/build/tools/vmaf

FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV DATA_ROOT=/data
# Unraid's convention: run as nobody:users and create files the way its shares expect
ENV PUID=99 PGID=100 UMASK=000
# Scratch space for shrinking videos: map it to the cache drive
ENV POTATO_WORK=/work

WORKDIR /app

# ffmpeg (with x265 and SVT-AV1) does the potato shrinking. The graphics drivers let it encode on a
# graphics chip when one is passed to the container: Intel (iHD, and its non-free build that 6th-10th
# gen chips need to encode; i965 for older ones) and AMD (Mesa). NVIDIA's come from its runtime.
RUN sed -i 's/^Components: main$/Components: main non-free/' /etc/apt/sources.list.d/debian.sources \
 && apt-get update && apt-get install -y --no-install-recommends ffmpeg \
    intel-media-va-driver-non-free i965-va-driver-shaders mesa-va-drivers \
 && rm -rf /var/lib/apt/lists/*
COPY --from=vmaf-builder /tmp/vmaf/libvmaf/build/tools/vmaf /usr/local/bin/vmaf
ENV NVIDIA_DRIVER_CAPABILITIES=compute,video,utility

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py tautulli.py db.py figures.py settings.py volumes.py media.py presets.py hardware.py worker.py run.py check_delete_isolation.py ./
COPY templates templates
COPY static static

RUN mkdir -p /data

EXPOSE 5000

ENV POTATO_DB=/config/potato.db
RUN mkdir -p /config && python check_delete_isolation.py

CMD ["python", "run.py"]