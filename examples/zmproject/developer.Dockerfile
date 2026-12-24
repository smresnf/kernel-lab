ARG BASE_IMAGE=localhost/kernel-lab-executor:0.177.3
FROM ${BASE_IMAGE}
USER root
RUN apt-get update && apt-get install -y --no-install-recommends \
    git git-lfs python3 ccache libedit2 ripgrep util-linux && \
    rm -r /var/lib/apt/lists/* && \
    mkdir -p /work/zmkernel/vendor /work/zmviewer/vendor/imgui /work/zmverifier/vendor \
             /work/zmviewer/data /work/.codex/tool && chown -R 1000:1000 /work
USER 1000:1000
RUN git lfs version && rg --version && ccache --version
