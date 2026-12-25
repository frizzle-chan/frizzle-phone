# The devcontainer only: Bazel builds the production image (//:image).
FROM cgr.dev/chainguard/wolfi-base:latest@sha256:0832f44406b8c9adac5783a829e2cae1daa7a7f32f56e61135f13151995385fc

# apko.yaml lists the packages; the lock has the exact versions.
COPY .devcontainer/apko.lock.json /tmp/
# hadolint ignore=DL3018,SC2086
RUN packages=$(awk -F'"' -v arch="$(apk --print-arch)" ' \
        $2 == "name" { name = $4 } \
        $2 == "version" { version = $4 } \
        $2 == "architecture" && $4 == arch && name !~ "/" { print name "=" version }' /tmp/apko.lock.json) \
 && echo https://packages.wolfi.dev/os > /etc/apk/repositories \
 && apk add --no-cache $packages \
 && rm /tmp/apko.lock.json

SHELL ["/bin/bash", "-o", "pipefail", "-c"]

RUN addgroup -g 1000 frizzle_phone \
 && adduser -D -u 1000 -G frizzle_phone -s /bin/zsh frizzle_phone \
 && install -d -o frizzle_phone -g frizzle_phone /app /opt/aqua

RUN case "$(uname -m)" in \
      x86_64) arch=amd64 sum=3b0b97bf537eb3d538687b9817af1c58bed8d7ccbf61bf97d5ab62884185aef4 ;; \
      aarch64) arch=arm64 sum=cdc2dafc131a7166d900597116b93be5602a57772e87708fada24dace6682b61 ;; \
    esac \
 && curl -fsSL -o /tmp/aqua.tgz "https://github.com/aquaproj/aqua/releases/download/v2.66.7/aqua_linux_$arch.tar.gz" \
 && echo "$sum  /tmp/aqua.tgz" | sha256sum -c \
 && mkdir -p /usr/local/bin \
 && tar -xzf /tmp/aqua.tgz -C /usr/local/bin aqua \
 && rm /tmp/aqua.tgz

USER frizzle_phone
WORKDIR /app

ENV LANG=en_US.UTF-8 \
    LC_ALL=en_US.UTF-8 \
    DISABLE_TELEMETRY=1 \
    PYTHONFAULTHANDLER=1 \
    PYTHONHASHSEED=random \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy

# aqua installs uv and bazel, as pinned in aqua.yaml.
ENV AQUA_ROOT_DIR=/opt/aqua \
    AQUA_GLOBAL_CONFIG=/app/aqua.yaml \
    PATH=/app/.venv/bin:/opt/aqua/bin:$PATH
COPY aqua.yaml aqua-checksums.json .python-version ./
RUN aqua install --all \
 && uv python install

CMD ["sleep", "infinity"]
