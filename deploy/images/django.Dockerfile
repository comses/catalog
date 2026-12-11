FROM python:3.15-slim@sha256:b70a7fb3e60ceaf202ec9643be7d05cfddd334840ec58c54cda64242d743e41d AS base

ARG RUN_SCRIPT=./deploy/docker/dev.sh
ARG CATALOG_REVISION=unknown
ARG CITATION_REVISION=unknown
ARG CATALOG_SOURCE=https://github.com/comses/catalog
ARG CATALOG_VERSION=unknown
ARG CATALOG_BUILD_RUN=unknown

# The release manifest reads its build facts from these labels and the image's
# creation time, so a rerun that reuses a published image regenerates the same manifest.
LABEL org.opencontainers.image.source="${CATALOG_SOURCE}" \
      org.opencontainers.image.revision="${CATALOG_REVISION}" \
      org.opencontainers.image.version="${CATALOG_VERSION}" \
      org.comses.catalog.citation-revision="${CITATION_REVISION}" \
      org.comses.catalog.build-run="${CATALOG_BUILD_RUN}"

# OS-level operational tooling preserved from the legacy Focal image:
# git/curl for ops. The PostgreSQL 18 client comes from
# PGDG, the same build the postgres:18 image uses, for the in-container
# backups. The locked dependencies install without the legacy system
# Python and native build toolchain packages.
RUN apt-get update \
    && apt-get install --no-install-recommends -q -y \
        ca-certificates \
        cron \
        curl \
        git \
        gnupg \
    && curl -fsSL https://www.postgresql.org/media/keys/ACCC4CF8.asc \
        | gpg --dearmor -o /usr/share/keyrings/postgresql.gpg \
    && . /etc/os-release \
    && echo "deb [signed-by=/usr/share/keyrings/postgresql.gpg] https://apt.postgresql.org/pub/repos/apt ${VERSION_CODENAME}-pgdg main" \
        > /etc/apt/sources.list.d/pgdg.list \
    && apt-get update \
    && apt-get install --no-install-recommends -q -y postgresql-client-18 \
    && apt-get purge -y gnupg \
    && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# Pin Astral's multi-platform uv image for reproducible locked installs.
COPY --from=ghcr.io/astral-sh/uv:0.13.13@sha256:b22461f453ec935bce4a4c3f81f6a0b108868936a28d19ba268187a561bb27af /uv /uvx /usr/local/bin/

WORKDIR /code

# The root project resolves "citation" as an editable path dependency, so
# the citation checkout must be in place before the locked sync can build
# and install it.
COPY citation /code/citation
COPY pyproject.toml uv.lock /code/

# Install the locked production dependencies (no dev dependency group).
# The venv lives outside /code so the dev `.: /code` bind mount can never
# shadow or clobber it.
ENV UV_PROJECT_ENVIRONMENT=/opt/venv
RUN uv sync --locked --no-dev
ENV PATH="/opt/venv/bin:$PATH"

# Install maintenance jobs for the dedicated scheduler service; the nightly
# backup runs at the time the infrastructure declares for this workload.
COPY deploy/cron/catalog-backup.crontab /etc/cron.d/catalog-backup
RUN chmod 0644 /etc/cron.d/catalog-backup \
    && mkdir -p /catalog/socket /etc/service/django

COPY . /code

COPY ${RUN_SCRIPT} /etc/service/django/run
RUN chmod a+x /etc/service/django/run

# The legacy image started this script through runit (/sbin/my_init);
# running the same script directly preserves the foreground service
# behavior (dev.sh/prod.sh both exec their server process).
CMD ["/etc/service/django/run"]
