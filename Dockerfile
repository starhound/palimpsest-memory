FROM golang:1.27-alpine@sha256:d200d2dd76b03a99b52651fd1325aff7dcd35422c35c01bac56571b0507f3deb AS glab-build
ARG TARGETARCH
ARG TARGETVARIANT
WORKDIR /src
RUN wget -q -O /tmp/glab-source.tar.gz https://gitlab.com/gitlab-org/cli/-/releases/v1.128.0/downloads/glab_1.128.0_source.tar.gz \
    && echo '908296f5aae4d63bb942f6da57910774fb67df79cfe0167caa0d8cb73e7e6a40  /tmp/glab-source.tar.gz' | sha256sum -c - \
    && tar -xzf /tmp/glab-source.tar.gz -C /src \
    && mkdir -p /out \
    && if [ "$TARGETARCH" = "arm" ]; then export GOARM="${TARGETVARIANT#v}"; fi \
    && GOMAXPROCS=2 CGO_ENABLED=0 GOOS=linux GOARCH="$TARGETARCH" go build -p=2 -trimpath -ldflags='-s -w -X main.version=v1.128.0 -X main.commit=519ea19f7d3e9c701a4063f277ae27254bbafdad' -o /out/glab ./cmd/glab

# Retain vetted notice filenames from the verified vendor tree, including nested
# attributions. Keep module paths and cover every target without copying source.
RUN umask 022 \
    && mkdir -p "/out/notices" \
    && find vendor -type f \( \
        -name LICENSE -o -name LICENSE.txt -o -name LICENSE.md -o -name LICENSE-MIT \
        -o -name LICENSE.libyaml -o -name NOTICE -o -name NOTICE.txt \
        -o -name COPYING -o -name AUTHORS -o -name PATENTS \) \
        -exec sh -ec 'for file do \
            dest="/out/notices/${file#vendor/}"; \
            mkdir -p "${dest%/*}"; \
            install -m 0644 "$file" "$dest"; \
        done' sh {} +

FROM python:3.14-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1

RUN apt-get update && apt-get install -y --no-install-recommends git gh rclone ca-certificates && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY palimpsest ./palimpsest
COPY adapters ./adapters
COPY contracts ./contracts
COPY integrations ./integrations
COPY --from=glab-build /out/glab /usr/local/bin/glab
COPY --from=glab-build /src/LICENSE /usr/share/doc/glab/copyright
COPY --from=glab-build /out/notices/ /usr/share/doc/glab/third-party/

ARG PALIMPSEST_EXTRAS="documents"
ARG PALIMPSEST_SOURCE_COMMIT="unknown"
ARG PALIMPSEST_PACKAGE_VERSION="unknown"
ARG PALIMPSEST_SCHEMA_FINGERPRINT="unknown"
ARG PALIMPSEST_SURFACE_FINGERPRINT="unknown"
LABEL org.opencontainers.image.revision=$PALIMPSEST_SOURCE_COMMIT \
      org.opencontainers.image.version=$PALIMPSEST_PACKAGE_VERSION \
      org.opencontainers.image.source="https://github.com/starhound/palimpsest-memory" \
      io.palimpsest.store-schema=$PALIMPSEST_SCHEMA_FINGERPRINT \
      io.palimpsest.surface=$PALIMPSEST_SURFACE_FINGERPRINT
RUN if [ -n "$PALIMPSEST_EXTRAS" ]; then pip install --no-cache-dir ".[${PALIMPSEST_EXTRAS}]"; else pip install --no-cache-dir --no-deps .; fi
RUN glab auth login --help | grep -q -- '--device'

RUN useradd --create-home --uid 10001 palimpsest \
    && mkdir -p /data \
    && chown -R palimpsest:palimpsest /app /data
USER palimpsest

VOLUME ["/data"]
EXPOSE 15400

ENTRYPOINT ["python", "-m", "adapters.global_http"]
CMD ["--db", "/data/memory.sqlite3", "--host", "0.0.0.0", "--port", "15400"]
