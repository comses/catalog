#!/usr/bin/env bash

# Local entry points for the Docker CI checks and publish-once release contract.
set -o errexit
set -o nounset
set -o pipefail

inspect_image() {
    local image="$1"
    local revision citation_revision
    revision="$(git rev-parse HEAD)"
    citation_revision="$(git rev-parse HEAD:citation)"
    test "$(docker image inspect "${image}" --format '{{index .Config.Labels "org.opencontainers.image.revision"}}')" = "${revision}"
    test "$(docker image inspect "${image}" --format '{{index .Config.Labels "org.comses.catalog.citation-revision"}}')" = "${citation_revision}"
    docker run --rm --network none "${image}" sh -ec '
        test ! -e /code/citation/docker-compose.yml
        test ! -e /code/citation/docker/config/django/config.ini
    '
}

validate_scripts() {
    local script
    local -a scripts=(
        scripts/ci.sh
        scripts/compose.sh
        scripts/deploy.sh
        scripts/publish-release.sh
        scripts/dev-restore.sh
        scripts/checkout-archive-release.sh
        scripts/checkout-citation.sh
        deploy/docker/prod.sh
        deploy/docker/scheduler.sh
        deploy/cron/backup_database
    )
    for script in "${scripts[@]}"; do
        bash -n "${script}"
    done
    shellcheck "${scripts[@]}"
    python3 -m py_compile scripts/catalogctl/*.py scripts/deploy.py scripts/release_manifest.py scripts/tests/*.py
    make deploy-controller-test
}

validate_compose() {
    CATALOG_BUNDLE_REVISION="$(git rev-parse HEAD)"
    export CATALOG_BUNDLE_REVISION
    export CATALOG_CONFIG_DIR="${PWD}/deploy/conf"
    export CATALOG_SHARED_DIR=/srv/apps/comses-catalog/docker/deploy/shared
    export CATALOG_BACKUP_DIR=/srv/backups/comses_model_catalog
    export CATALOG_BUNDLE_DIR="${PWD}"
    export CATALOG_HTTP_BIND=127.0.0.1:80
    export CATALOG_SEARCH_VOLUME=
    export CATALOG_SENTRY_DSN=
    export CATALOG_SENTRY_NETWORK_INTERNAL=true
    local environment domain rendered
    for environment in staging prod; do
        domain=catalog.comses.net
        if [[ "${environment}" == staging ]]; then
            domain=staging-catalog.comses.net
        fi
        rendered="${temporary}/${environment}.yml"
        CATALOG_ENV="${environment}" CATALOG_DOMAIN="${domain}" \
            bash scripts/compose.sh "${environment}" "${rendered}"
        docker compose -f "${rendered}" config --quiet
        docker compose -f "${rendered}" config --format json > "${temporary}/services.json"
        python3 - "${temporary}/services.json" "${environment}" <<'PYTHON'
import json
import sys

with open(sys.argv[1]) as config:
    project = json.load(config)
services = project["services"]
assert project["volumes"]["esdata8"]["name"] == f'{project["name"]}_esdata8'
assert project["networks"]["archive_backend"]["internal"]
assert project["networks"]["archive_telemetry"]["internal"]
for name in ("db", "redis", "elasticsearch"):
    assert set(services[name]["networks"]) == {"archive_backend"}
for name in ("django", "scheduler"):
    assert set(services[name]["networks"]) == {"archive_backend", "archive_telemetry"}
assert set(services["nginx"]["networks"]) == {"archive_edge"}
web = services["django"]
assert web["environment"]["DJANGO_SETTINGS_MODULE"] == f"catalog.settings.{sys.argv[2]}"
assert web["environment"]["DB_USER"] == "catalog_archive_reader"
assert {secret["source"] for secret in web["secrets"]} == {"catalog_archive_config"}
assert all(mount["type"] == "volume" for mount in web["volumes"])
assert {service for service, spec in services.items() if spec.get("ports")} == {"nginx"}
assert any(mount["target"] == "/shared/backups" for mount in services["scheduler"]["volumes"])
assert {name for name, service in services.items() if service.get("logging", {}).get("driver") == "syslog"} == {
    "django", "nginx"
}
for name in ("django", "nginx"):
    options = services[name]["logging"]["options"]
    assert options["syslog-address"] == "unixgram:///run/catalog-logging/syslog"
    assert options["tag"] == f"catalog-{name}"
    assert options["mode"] == "non-blocking"
PYTHON
    done

    local nginx_image
    nginx_image=$(python3 -c 'import json,sys; print(json.load(open(sys.argv[1]))["services"]["nginx"]["image"])' "${temporary}/services.json")
    docker run --rm --network none -v "${PWD}/deploy/nginx/catalog-haproxy.conf:/etc/nginx/nginx.conf:ro" \
        "${nginx_image}" sh -ec '
            mkdir -p /catalog
            nginx
            for path in /publications /publications/123 /visualization; do
                test "$(curl -s -o /dev/null -w "%{http_code} %{redirect_url}" "http://localhost$path?q=test")" = "301 http://localhost$path/?q=test"
            done
            test "$(curl -s -o /dev/null -w "%{http_code}" http://localhost/admin)" = 404
        '
}

smoke_test_image() (
    # Set the project before rendering so Compose also scopes the generated volume and network names.
    export COMPOSE_PROJECT_NAME="catalog-smoke-${BASHPID}"
    export CATALOG_SEARCH_VOLUME="${COMPOSE_PROJECT_NAME}_esdata-rehearsal"
    export CATALOG_CONFIG_DIR="${temporary}/config"
    export CATALOG_BACKUP_DIR="${temporary}/backups"
    export CATALOG_BUNDLE_DIR="${PWD}"
    export CATALOG_ENV=staging CATALOG_DOMAIN=staging-catalog.comses.net CATALOG_HTTP_BIND=127.0.0.1:80
    CATALOG_BUNDLE_REVISION="$(git rev-parse HEAD)"
    export CATALOG_BUNDLE_REVISION
    mkdir "${CATALOG_CONFIG_DIR}" "${CATALOG_BACKUP_DIR}"
    printf '%s\n' smoke-db > "${CATALOG_CONFIG_DIR}/postgres_password"
    printf '[db]\nPASSWORD=%s\n[django]\nSECRET_KEY=smoke-only\nAUDIT_ACCOUNT_USERNAME=\n' smoke-db > "${CATALOG_CONFIG_DIR}/config.ini"
    printf '[db]\nPASSWORD=%s\n[django]\nSECRET_KEY=smoke-only\nAUDIT_ACCOUNT_USERNAME=\n' smoke-reader > "${CATALOG_CONFIG_DIR}/archive.ini"
    bash scripts/compose.sh staging "${temporary}/staging.yml"
    # Supply host-independent logging and let CI observe a crash without restart loops.
    cat > "${temporary}/smoke.yml" <<'YAML'
services:
  django:
    logging: !override { driver: local }
    restart: "no"
    healthcheck:
      interval: 2s
      start_period: 0s
      retries: 20
  nginx:
    logging: !override { driver: local }
    restart: "no"
    ports: !reset []
    healthcheck:
      interval: 2s
      start_period: 0s
      retries: 5
YAML
    compose=(docker compose -p "${COMPOSE_PROJECT_NAME}" -f "${temporary}/staging.yml" -f "${temporary}/smoke.yml")
    trap '
        if (( $? != 0 )); then
            "${compose[@]}" logs --no-color --tail 100 >&2 || true
        fi
        "${compose[@]}" down --volumes
    ' EXIT
    "${compose[@]}" up -d --wait --wait-timeout 90 db redis elasticsearch
    "${compose[@]}" run --rm --no-deps scheduler python3 manage.py migrate --noinput
    "${compose[@]}" run --rm --no-deps scheduler python3 manage.py configure_archive_reader
    "${compose[@]}" up -d --wait --wait-timeout 60 nginx
    # shellcheck disable=SC2016 # Commands expand inside the nginx container.
    "${compose[@]}" exec -T nginx sh -ec '
        request() {
            curl -sS --max-time 10 -H "Host: staging-catalog.comses.net" "$@"
        }
        test "$(request -o /tmp/catalog-home -w "%{http_code}" http://127.0.0.1/)" = 200
        grep -q "CoMSES Catalog" /tmp/catalog-home
        test "$(request -o /dev/null -w "%{http_code}" http://127.0.0.1/static/admin/css/base.css)" = 200
        for path in /admin/ /curator/export/ /merges/ /api/publications/ /accounts/login/; do
            test "$(request -o /dev/null -w "%{http_code}" "http://127.0.0.1$path")" = 404
        done
        test "$(request -o /dev/null -w "%{http_code}" -X POST http://127.0.0.1/)" = 405
        request -f http://127.0.0.1/robots.txt > /tmp/catalog-robots
        grep -Fxq "Disallow: /" /tmp/catalog-robots
    '
)

publish_manifest() {
    local image_name="$1" revision="$2" tags reference
    local tag="manifest-sha-${revision}"
    reference="${image_name}:${tag}"
    tags="$(oras repo tags "${image_name}")"
    if ! grep -Fxq "${tag}" <<<"${tags}"; then
        oras push --artifact-type application/vnd.comses.catalog.release.v1+json \
            "${reference}" release-manifest.json:application/json
    fi
    mkdir "${temporary}/published"
    oras pull --output "${temporary}/published" "${reference}"
    if ! cmp -s release-manifest.json "${temporary}/published/release-manifest.json"; then
        echo "ERROR: ${reference} does not match the release manifest for this build" >&2
        return 1
    fi
}

upload_image() (
    set -o errexit
    local revision image_name package_path owner scope tags published digest attempt
    revision="$(git rev-parse HEAD)"
    image_name="${CATALOG_IMAGE%:*}"
    package_path="${image_name#ghcr.io/}"
    owner="${package_path%%/*}"
    if [ "$(gh api "users/${owner}" --jq .type)" = Organization ]; then
        scope="orgs/${owner}"
    else
        scope="users/${owner}"
    fi
    # A commit's image is published once; GHCR answers a missing package with 403, the API with 404.
    if tags="$(gh api --paginate "${scope}/packages/container/${image_name##*/}/versions" \
            --jq '.[].metadata.container.tags[]' 2>"${temporary}/packages.err")"; then
        published="$(grep -Fxc "sha-${revision}" <<<"${tags}" || true)"
    elif grep -q 'HTTP 404' "${temporary}/packages.err"; then
        published=0
    else
        cat "${temporary}/packages.err" >&2
        exit 1
    fi
    if [ "${published}" -gt 0 ]; then
        echo "sha-${revision} is already published; reusing its digest" >&2
        docker pull "${CATALOG_IMAGE}" >&2
        digest="$(docker image inspect "${CATALOG_IMAGE}" --format '{{range .RepoDigests}}{{println .}}{{end}}' \
            | sed -n "s|^${image_name}@||p" | head -n 1)"
    else
        for attempt in 1 2 3; do
            if make image-push | tee "${temporary}/image-push.log" >&2; then
                break
            fi
            if [[ "${attempt}" == 3 ]]; then
                echo "ERROR: failed to upload ${CATALOG_IMAGE} after ${attempt} attempts" >&2
                return 1
            fi
            sleep 5
        done
        digest="$(sed -n 's/.*digest: \(sha256:[0-9a-f]\{64\}\).*/\1/p' "${temporary}/image-push.log" | tail -n 1)"
    fi
    if [[ ! "${digest}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo "ERROR: GHCR did not provide a valid digest for ${CATALOG_IMAGE}" >&2
        return 1
    fi
    printf '%s@%s\n' "${image_name}" "${digest}"
)

publish_image_manifest() {
    local image_digest="$1"
    if [[ "${image_digest}" != *@* || ! "${image_digest##*@}" =~ ^sha256:[0-9a-f]{64}$ ]]; then
        echo "ERROR: publishing a manifest requires the tested image by digest" >&2
        return 1
    fi
    docker pull "${image_digest}"
    inspect_image "${image_digest}"
    python3 scripts/release_manifest.py write --image "${image_digest}" --output release-manifest.json
    publish_manifest "${image_digest%@*}" "$(git rev-parse HEAD)"
}

temporary="$(mktemp -d)"
trap 'rm -rf "${temporary}"' EXIT

case "${1:-}" in
    check) validate_scripts ;;
    compose-check) validate_compose ;;
    image-check)
        docker run --rm "${CATALOG_IMAGE}" gunicorn --version
        inspect_image "${CATALOG_IMAGE}"
        ;;
    image-smoke) smoke_test_image ;;
    upload-image)
        image_digest="$(upload_image)"
        printf 'image=%s\n' "${image_digest}" >> "${GITHUB_OUTPUT}"
        ;;
    publish-image-manifest) publish_image_manifest "${2:-}" ;;
    publish)
        image_digest="$(upload_image)"
        publish_image_manifest "${image_digest}"
        ;;
    *) echo "usage: $0 <check|compose-check|image-check|image-smoke|upload-image|publish-image-manifest|publish>" >&2; exit 1 ;;
esac
