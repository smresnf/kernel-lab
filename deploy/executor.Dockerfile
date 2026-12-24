ARG BASE_IMAGE=localhost/kernel-lab-cxx:1
FROM ${BASE_IMAGE}
COPY codex-exec-server /usr/local/bin/codex-exec-server
RUN mkdir -p /work /out /home/runner && chown 1000:1000 /work /out /home/runner
ENV HOME=/home/runner
WORKDIR /work
USER 1000:1000
