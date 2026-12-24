FROM ubuntu:24.04
RUN apt-get update && apt-get install -y --no-install-recommends g++ make cmake ninja-build git ripgrep ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && mkdir -p /out /tests /logs /work && chown 1000:1000 /out /tests /logs /work
WORKDIR /work
