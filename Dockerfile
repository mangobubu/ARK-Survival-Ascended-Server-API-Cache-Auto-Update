ARG ASA_REGISTRY=docker.io
FROM ${ASA_REGISTRY}/library/ubuntu:26.04

ARG ASA_REGION=auto
ARG TARGETARCH
COPY scripts/install-runtime.sh scripts/source-region.sh /tmp/scripts/
RUN --mount=type=bind,source=vendor/DepotDownloader_3.4.0/${TARGETARCH}.zip,target=/tmp/depot.zip \
    DEBIAN_FRONTEND=noninteractive bash /tmp/scripts/install-runtime.sh --docker /tmp/depot.zip \
    && rm -rf /tmp/scripts \
    && rm -rf /var/lib/apt/lists/* \
    && groupadd --gid 10001 asa-cache \
    && useradd --uid 10001 --gid asa-cache --no-create-home --home-dir /var/lib/asa-cache asa-cache \
    && install -d -o asa-cache -g asa-cache -m 0755 /var/lib/asa-cache \
    && install -d -o asa-cache -g asa-cache -m 0711 /srv/asa-cache-published \
    && ln -s /usr/local/lib/asa-cache/asa_cache.py /usr/local/bin/asa-cache \
    && ln -s publish_cache.py /usr/local/lib/asa-cache/publish-cache

COPY --chmod=0644 cache_files.py public_catalog.py scripts/prepare_published.py /usr/local/lib/asa-cache/
COPY --chmod=0755 asa_cache.py publish_cache.py /usr/local/lib/asa-cache/
COPY --chmod=0755 docker-entrypoint.sh /usr/local/bin/asa-cache-entrypoint
ENV STATE_DIRECTORY=/var/lib/asa-cache HOME=/var/lib/asa-cache PYTHONUNBUFFERED=1
WORKDIR /var/lib/asa-cache
VOLUME ["/var/lib/asa-cache"]
ENTRYPOINT ["/usr/local/bin/asa-cache-entrypoint"]
CMD ["watch"]
