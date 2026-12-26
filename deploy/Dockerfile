FROM ubuntu:24.04
ARG UBUNTU_MIRROR
RUN if [ -n "$UBUNTU_MIRROR" ]; then sed -i "s|^URIs: .*|URIs: $UBUNTU_MIRROR|" /etc/apt/sources.list.d/ubuntu.sources; fi \
    && apt-get update && apt-get install -y --no-install-recommends g++ make cmake ninja-build git ripgrep ca-certificates python3 \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /out /tests /logs /work && chown 1000:1000 /out /tests /logs /work
WORKDIR /work
