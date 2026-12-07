# Release and deployment runbook

This is the canonical operator guide for preparing and deploying Catalog releases.
It assumes the maintainer works directly in `comses/catalog` and `comses/citation` through topic branches and pull requests.
Use [deployment-acceptance-testing.md](deployment-acceptance-testing.md) only when validating the release machinery on personal forks and disposable hosts.

Staging and production are independent installations.
Each has its own database, credentials, backups, and release state, and each runs its own migrations.
They never share databases, volumes, Compose files, or release state.
Both deploy the same release manifest, so they run the same image digests.

The host interface is a set of explicit phases.
Each phase prints one JSON result on stdout, writes progress to stderr and exits non-zero when a check fails. Check `make status` before retrying an interrupted phase. Repeating `backup` takes another dump, and repeating a successful `rollback` switches releases again.
`make deploy` fetches the manifest and runs the phases for an existing managed installation. Operators approve staging and run recovery phases directly.
The infrastructure deployment adapter is deferred pending agreement with the infrastructure maintainer.
An orchestration caller can hold `.backup.lock` across consecutive phases and pass its open descriptor through `CATALOG_LOCK_FD`.
The controller verifies that the descriptor names the host's backup lock and leaves its ownership with the caller; `status` advertises `lock_protocol=inherited-fd-v1`.
Run `backup` before taking that outer lock, because backup capture takes the same lock inside its application container.
An interrupted SSH client does not prove that the remote deployment stopped; reconnect, check for a running controller and inspect `make status` before recovery, following [Failures and recovery](#failures-and-recovery).
Maintenance mode is not part of this first version, so the site is unavailable between `drain` and `activate`.

Use `make help` as the command index.
Stop at the first unexplained failure.

## Release lifecycle

1. Merge to `main`. CI tests the checkout, builds and checks the production image, and publishes it as `ghcr.io/comses/catalog:sha-<commit>` with a companion release manifest at `ghcr.io/comses/catalog:manifest-sha-<commit>`.
2. Deploy that manifest to staging and complete QA.
3. Publish a final GitHub Release for the staging-approved commit. Wait for CI to promote its image digest and verify the release manifest byte-for-byte.
4. Deploy the staging-approved manifest to production.

A release is identified by its manifest's SHA-256 and image digest.
A rebuilt or republished image is a new release and needs its own QA.

## Choose the procedure

| Situation | Procedure |
| --- | --- |
| Host has an active release | [Release on an existing host](#4-release-on-an-existing-host) |
| New or replacement host with no active release | [First deployment from a dump](#7-first-deployment-from-a-dump) |
| Host still runs the single-host stack (Compose project `catalog`) | [Cut production over from the single-host stack](#8-cut-production-over-from-the-single-host-stack) |
| A phase failed or was interrupted | [Failures and recovery](#failures-and-recovery) |

`make status` shows the active release, the rollback release, the candidate's stages, and any open journal.
`make restore` is refused once a host has an active release.

## Release manifest

CI writes `release-manifest.json` (schema 2) for every published `main` build:

| Field | Meaning |
| --- | --- |
| `catalog_revision` | Catalog commit; also the configuration revision of the Compose and nginx files |
| `citation_revision` | Citation commit pinned by the Catalog gitlink |
| `image` | application image as `name@sha256:<digest>` |
| `support_images` | digest-pinned PostgreSQL, Redis, Elasticsearch, and nginx images |
| `search_backend` | the Elasticsearch image in use |
| `base_image` | Python base image of the application image |
| `dependencies` | Python and key package versions read from the image, plus the `uv.lock` hash |
| `build` | the CI run that built the image and the image's creation time, read from the image itself |

`make prepare` refuses a manifest whose commit is not the checkout's `HEAD`, whose image labels name other commits, or whose support images differ from what the commit renders.

Renovate proposes Dockerfile and Compose image tag and digest updates for manual review. Enable the GitHub App for Catalog to start opening PRs. Same-major PostgreSQL and Redis updates use the full deployment profile and staging QA. [Renovate GitHub App](https://github.com/apps/renovate) · [Service image transitions](#service-image-transitions)

## 1. Verify the changes locally

Run these commands from the Catalog topic branch on the workstation:

```sh
make bootstrap
make cite-config
docker compose build --pull django
make up
make check
make migrations-check
make cite-check
make cite-migrations-check
make test-all
make deploy-controller-test
```

Docker CI boots the production image with staging settings and checks a public page, a static asset, and the archive access restrictions through nginx before running the application suite. To reproduce that check locally:

```sh
make image-build image-check image-smoke CATALOG_IMAGE=catalog:smoke
```

When the release changes migrations, database access, search, exports, or visualization data, restore a representative dump and record a baseline:

```sh
make dev-restore DUMP=/absolute/path/catalog.sql.xz CONFIRM=comses_catalog
docker compose exec -T django python3 manage.py shell -c \
"from citation.models import Publication; print('all=', Publication.objects.count()); print('primary=', Publication.api.primary().count()); print('public=', Publication.api.primary().reviewed().count())" </dev/null
```

Create or update the local-only curator account, then sign in at <http://localhost:8000/accounts/login/>:

```sh
docker compose exec -T django python3 manage.py shell -c \
"from django.contrib.auth import get_user_model; User = get_user_model(); user, _ = User.objects.get_or_create(username='local-curator', defaults={'email': 'local-curator@example.invalid'}); user.is_active = True; user.is_staff = True; user.is_superuser = True; user.save(); print('local-curator is ready')" </dev/null
docker compose exec django python3 manage.py changepassword local-curator
```

Verify in the browser:

1. The home page, one publication page, `/publications/?search=CORMAS`, a zero-result search, and `/visualization/?search=CORMAS` render with the footer.
2. `/curator/export/` has one row per primary publication, keeps multiple authors in one CSV cell, and leaves later columns aligned.
3. `/merges/` and `/merges/create/` load.
4. A reviewed publication changed to `UNREVIEWED` disappears from public search but stays in curator search.
5. Restored to `REVIEWED`, it returns to public search.

## 2. Merge Citation and Catalog

Pull requests build and test but publish nothing.
Never push release work directly to either `main` branch.

When Citation changed, merge its pull request first, then pin the merge commit in Catalog:

```sh
CITATION_UPSTREAM_SHA="$(gh pr view "$CITATION_PR_URL" --repo comses/citation --json mergeCommit --jq .mergeCommit.oid)"
git -C citation fetch origin main
git -C citation checkout "$CITATION_UPSTREAM_SHA"
git add citation
git commit -m 'chore: update Citation revision'
```

When Citation did not change, confirm the pinned commit is on upstream `main`:

```sh
git -C citation fetch origin main
git -C citation merge-base --is-ancestor "$(git rev-parse HEAD:citation)" origin/main
```

Run all gates again, push the Catalog topic branch, open or reuse its pull request, wait for its checks, and merge after review.
Record the merge commit:

```sh
RELEASE_COMMIT="$(gh pr view "$CATALOG_PR_URL" --repo comses/catalog --json mergeCommit --jq .mergeCommit.oid)"
```

## 3. Get the release manifest

### Configure private GHCR access

The `ghcr.io/comses/catalog` package is private. Its image and companion manifest share the same package permissions. Obtain a registry credential with package read access from your deployment operator. Run the login as the account that runs `make deploy`. Set `GITHUB_USERNAME` to the username associated with the credential and enter the credential at the password prompt.

```sh
docker login ghcr.io --username "$GITHUB_USERNAME"
```

ORAS reuses Docker's login and any configured credential helper. Run both clients as the same user with the same Docker configuration directory. Verify access to the image and its companion manifest using the full commit SHA of a published build. Use `$HOME/.local/bin/oras` if the deploy command bootstrapped ORAS outside `PATH`. [ORAS authentication and credential helpers](https://oras.land/docs/how_to_guides/authentication/)

```sh
docker manifest inspect "ghcr.io/comses/catalog:sha-${RELEASE_COMMIT}" >/dev/null &&
oras resolve "ghcr.io/comses/catalog:manifest-sha-${RELEASE_COMMIT}"
```

### Recover a failed publication

After CI passes, the build job uploads the tested image to private GHCR. The separate `publish-manifest` job downloads that exact digest and publishes and verifies its release manifest.

If `publish-manifest` fails, open the original CI run and choose **Re-run failed jobs**. The retry uses the image already uploaded by the successful build job. If an existing GitHub Release failed promotion while waiting for the manifest, rerun its **Publish final release** job after the manifest is available.

If the publishing run stopped before uploading the image, rerun it to build the same commit. To start a publishing build for the current head of `main`, go to **Actions → CoMSES Docker CI → Run workflow**, select `main`, and enable **publish**. Leave it off to run checks only.

### Download the manifest manually

For a manual deployment, configure GHCR read access for Docker and ORAS on the workstation with a workstation credential. Wait for the `CoMSES Docker CI` run of that commit, then download and check its manifest with ORAS:

```sh
mkdir -p "$PWD/private/release-manifests"
MANIFEST_DIR="$(mktemp -d "$PWD/private/release-manifests/${RELEASE_COMMIT}.XXXXXX")"
oras pull --output "$MANIFEST_DIR" "ghcr.io/comses/catalog:manifest-sha-${RELEASE_COMMIT}"
MANIFEST="${MANIFEST_DIR}/release-manifest.json"
python3 scripts/release_manifest.py check "$MANIFEST" --revision "$RELEASE_COMMIT"
sha256sum "$MANIFEST"
```

The release workflow promotes this GHCR manifest to a GitHub Release asset. The asset on a published GitHub Release in the public Catalog repository is publicly downloadable.

### Install the host release selector

For manual deployment and cutover, set `ARCHIVE_FLOOR` to the approved full commit ID of the earliest eligible archive release. From the canonical repository, install the selector from the fetched main branch. The selector is installed outside the checkout and can be refreshed with the same floor, including after an interrupted installation.

```sh
(
    git fetch origin +refs/heads/main:refs/remotes/origin/main || exit 1
    selector=$(mktemp) || exit 1
    trap 'rm -f "$selector"' EXIT
    git show refs/remotes/origin/main:scripts/checkout-archive-release.sh > "$selector" || exit 1
    bash "$selector" --install "${ARCHIVE_FLOOR:?approved full commit required}"
) || exit 1
```

The installed selector fetches main before each checkout and accepts only revisions on that history at or above the floor. Ordinary rollback uses the saved release and checks its revision against the local floor before stopping services. Use the installed selector for manual and automated release selection. Keep the archive path and method restrictions at the upstream proxy during cutover and across releases.

## 4. Release on an existing host

### Deploy on a managed host

Run on the target host from a checkout containing `make deploy` after configuring [private GHCR access](#configure-private-ghcr-access). The command looks for ORAS on `PATH` and then in `~/.local/bin`. If both locations lack an executable on Linux amd64 or arm64, it downloads ORAS 1.4.0 from its official release, verifies the archive's SHA-256, and installs the binary in `~/.local/bin` for immediate use. On other platforms, install ORAS on `PATH` first. [ORAS installation guide](https://oras.land/docs/installation)

If the host has no archive floor, the command verifies the requested release and pins its commit as the floor. It installs the selector from `origin/main` and reuses any existing floor if the selector needs to be reinstalled. To allow rollback to an earlier archive release, install the selector with that approved floor before the first automated deployment.

To test an unreleased build after `publish-manifest` succeeds, set `RELEASE_COMMIT` to the full Catalog commit SHA from GitHub. The deploy command adds the GHCR tag prefix and fetches the companion manifest from private GHCR.

```sh
make deploy TARGET=staging RELEASE="$RELEASE_COMMIT"
```

After promotion succeeds, use the version tag to deploy the final release on staging. Run the command from a checkout that supports staging tags. An older checkout still accepts the full commit SHA.

```sh
make deploy TARGET=staging RELEASE=v2026.12.1
```

Both hosts use the published GitHub Release manifest when given a version tag. For older staging builds without a companion manifest, use a previously saved manifest or an unexpired historical Actions copy and run the manual phases below. See [Release to production](#6-release-to-production) for the production command.

Both targets verify the fixed host identity and the manifest's revision and image digest against the selected release. They check out the manifest revision in `/srv/apps/comses-catalog` and pull the image by digest. Run the command when the site can go offline. The default profile backs up and drains the active installation, applies pending migrations, and prepares search and visualization data before activation. Eligible same-major PostgreSQL and Redis updates reuse validated search indexes. The command then activates, validates, and prints the release report. An already active build is validated and reported without a new backup or drain. Before the first archive activation, confirm the upstream proxy restrictions are in place. If a phase fails, use `make status` in the canonical checkout and follow [Failures and recovery](#failures-and-recovery). For an unreleased build, finish staging QA before publishing the final release.

### Deploy image and dependency updates with `PROFILE=code`

Use this profile for a release containing an nginx image or `deploy/nginx/catalog-haproxy.conf` update, Catalog base image or locked dependency updates, or a Citation gitlink update limited to dependency files and other stateless assets. The controller checks the complete diff from the host's active release, so intervening application, migration, search, visualization, or other service configuration changes can require the full profile.

```sh
make deploy TARGET=staging RELEASE="$RELEASE_COMMIT" PROFILE=code
make deploy TARGET=prod RELEASE="$FINAL_TAG" PROFILE=code
```

Run the production command after staging QA and promotion of the final GitHub Release. This profile uses a verified backup from the last 24 hours and checks migrations, existing search indexes, aliases, and visualization cache readability before draining. If the candidate cannot decode the old visualization data, activation replaces only the visualization keys using data from PostgreSQL. Search indexes stay in place. Check the visualization page during staging QA. A brief interruption is still expected during activation. Run `make backup` if the scheduled backup is missing or too old. Use the default full profile when the changes require schema or search work or when deploying the controller feature itself for the first time.

### Run the phases manually

From the workstation, set `TARGET_SSH` to the staging or production host, then copy the manifest and connect:

```sh
scp "$MANIFEST" "${TARGET_SSH}:release-manifest.json" &&
ssh "$TARGET_SSH"
```

Configure [private GHCR access](#configure-private-ghcr-access) for the deploy account on the target host before preparing the release.

On the host, check out the manifest's commit in the canonical checkout and run the phases in order:

```sh
cd /srv/apps/comses-catalog || exit 1
MANIFEST="$HOME/release-manifest.json"
"$HOME/.local/bin/catalog-checkout-archive" "$MANIFEST" || exit 1
make host-check &&
make prepare MANIFEST="$MANIFEST" &&
make backup &&
make drain &&
CONFIRM_SCHEMA_MIGRATION=1 make migrate &&
make rebuild &&
make activate &&
make validate &&
make release-report
```

`prepare` checks out the pinned Citation commit, pulls and verifies the image, and renders the candidate while the current release keeps serving.
`backup` takes a fresh dump of the running release and verifies it; `migrate` refuses unless such a backup exists from the last 24 hours, taken before any earlier migration attempt.
`drain` stops the scheduler, then Django, and removes their containers, so a daemon restart or reboot cannot bring them back; the site is unavailable from here until `activate` succeeds.
`migrate` verifies and retains the active release's backup before it starts or replaces dependency containers. It prints and records the migration plan, applies pending migrations, and records whether anything was applied.
`rebuild` normally builds new search generations, validates their counts, switches the public alias, detaches obsolete curator and lookup aliases, and refreshes the visualization cache. Eligible PostgreSQL and Redis updates report `search_reused: true` and keep the existing search generations.
`activate` switches search to the generation `rebuild` validated, starts the new release, waits for every service's healthcheck, requests a page through nginx, then records it as active and keeps the previous release for rollback.
`validate` confirms that every required service is healthy, that the running containers use the manifest's images and commit, that no migrations are pending, that search validates, and that nginx answers.

Complete staging QA:

1. Compare database and search counts with the previous release report.
2. Through the staging edge, check home, search, a reviewed publication, visualizations and a zero-result search. Verify an unreviewed publication detail, `/curator/export/`, `/merges/`, `/api/publications/`, `/accounts/login/`, and `/admin/` return 404. A POST to a public page must return 405.
3. Confirm the release report uses `django.core.mail.backends.dummy.EmailBackend`. Check that only nginx publishes a port and the public Django container has no backup bind mount.
4. Record the approved manifest SHA-256 from `make status` or the release report.

Staging must never hold working SMTP credentials.
Staging serves a `robots.txt` that disallows all crawlers.

## 5. Publish the final release

Publishing a final GitHub Release approves its tagged commit for production
promotion. Use the GitHub web UI for the normal release:

1. After staging QA, open **Releases → Draft a new release**. Choose a
   `vYYYY.MM` or `vYYYY.MM.N` version that has yet to be released. Use an
   existing tag if it points to the exact commit in the staging report, or
   create a tag targeting `main` if its tip still matches the report.
2. Click **Publish release** with the prerelease option cleared. If GitHub
   release immutability is enabled, attach the manifest fetched in Section 3
   to the draft before publishing.
3. Open **Actions → Publish final release** and confirm the run for your
   release passes. The workflow promotes the existing GHCR image digest
   and verifies the published `release-manifest.json` against the GHCR
   copy. Continue to production when the run passes.

Publishing is the operator's approval step. CI prepares the release for
deployment, then the host deploy command consumes it. The web flow requires
no `gh release create`, `gh run list`, or `gh run watch` commands. [GitHub release publishing](https://docs.github.com/en/repositories/releasing-projects-on-github/managing-releases-in-a-repository#creating-a-release)

If the approved commit is earlier on `main` and has no version tag, the CLI
can publish a release for that exact SHA in one command. Set `FINAL_TAG` to
the unused version and `RELEASE_COMMIT` to the SHA from the staging report:

```sh
gh release create "$FINAL_TAG" --repo comses/catalog --target "$RELEASE_COMMIT" --generate-notes
```

## 6. Release to production

While production still runs the single-host stack, follow [Section 8](#8-cut-production-over-from-the-single-host-stack). Once production has an active managed release, set `FINAL_TAG` on that host to the approved tag from Section 5 and run:

```sh
make deploy TARGET=prod RELEASE="$FINAL_TAG"
```

The command downloads the asset from the published final GitHub Release. It checks the manifest revision against the Git tag and the image digest against the GHCR version tag before starting any deployment phase. For a manual release, download the manifest from the verified final GitHub Release, copy it to production and run the phases in Section 4.

Production runs the same read-only archive as staging. Only nginx joins the edge network. PostgreSQL, Elasticsearch, Redis, Django and the scheduler use the internal backend network. Django and the scheduler gain outbound access when [Sentry is configured](#sentry). No SMTP credentials are required.
Confirm that its release report shows the approved manifest, the dummy email backend, plausible counts, and a verified `latest_backup`. The default profile's `migrate` result identifies the pre-migration backup. In `PROFILE=code`, the `code-ready` result names the existing backup verified before drain. A scheduled backup can become the latest by the time the report runs. Repeat the browser checks through `https://catalog.comses.net`.

### Emergency deployment by build SHA

On an already managed production host, use the full commit SHA of the
published GHCR build in `RELEASE_COMMIT`:

```sh
make deploy TARGET=prod RELEASE="$RELEASE_COMMIT" EMERGENCY=1
```

This resolves the image and manifest directly from GHCR and applies the
normal host, archive floor, backup, migration, and validation checks.
Record the deployed commit and manifest SHA-256 in the incident record.

## 7. First deployment from a dump

Use this only for a new or replacement host with no active release.
`make prepare` refuses such a host while Docker has any containers or volumes in the `comses-catalog` Compose project.
A host that still runs the single-host stack (Compose project `catalog`) follows Section 8 instead.
A first production deployment requires the final release from Section 5.

The host needs Git, GNU Make, Python 3.12 or newer (3.10.12+ and 3.11.4+ also work), `xz`, Docker Engine, Docker Compose v2 or newer, and an operator in the `docker` group.
The CoMSES infrastructure creates the operator's checkout at `/srv/apps/comses-catalog` and backups root at `/srv/backups/comses_model_catalog`, and sets `vm.max_map_count`; nothing on the application side needs root.
On any other host, see the acceptance guide for reproducing that layout.

Copy the manifest, the dump, and its checksum from the workstation:

```sh
(cd "$(dirname "$DUMP")" && sha256sum "$(basename "$DUMP")" > "$(basename "$DUMP").sha256")
scp "$MANIFEST" "${TARGET_SSH}:release-manifest.json"
scp "$DUMP" "${DUMP}.sha256" "${TARGET_SSH}:"
```

On the host, check out the commit and provision the fixed identity.
On CoMSES hosts, converge the Catalog host in the infrastructure inventory first.
Ansible writes `host.env` with the environment and the private IPv4 bind for
HAProxy. As the deploy user, read
`/srv/apps/comses-catalog/docker/deploy/host.env` and confirm its identity and
bind against inventory before running `make configure`. If the file is
missing, finish infrastructure convergence first.
On standalone hosts, `make configure` also writes `host.env` and defaults the
bind to `127.0.0.1:80`. If the proxy connects to a different address, pass
`HTTP_BIND=<address>:<port>` explicitly.

Set `HOST_ID=staging` on staging or `HOST_ID=prod` on production.

```sh
cd /srv/apps/comses-catalog || exit 1
MANIFEST="$HOME/release-manifest.json"
"$HOME/.local/bin/catalog-checkout-archive" "$MANIFEST" || exit 1
make storage-prepare
make storage-preflight
make configure HOST_ID="${HOST_ID:?set the deployment host identity}"
"${EDITOR:-vi}" /srv/apps/comses-catalog/docker/secrets/config.ini
make host-check
```

`storage-prepare` creates the owner-only directories under `docker/` as the operator and never touches the backups root.
`storage-preflight` changes nothing: it confirms the `/srv` mount, the canonical checkout, those directories, the infrastructure's backups directory, and the kernel setting, so a host the infrastructure has not converged fails here rather than later.
`configure` runs as the operator and generates the database and Django secrets
once. It checks that any existing host identity matches `HOST_ID` and reuses
the recorded HTTP bind when the command omits `HTTP_BIND`.
Revoke legacy SMTP credentials after retiring the mail-enabled installation.

Restore and activate:

```sh
make prepare MANIFEST="$MANIFEST" &&
make restore DUMP="$HOME/catalog.sql.xz" CONFIRM=comses_catalog &&
CONFIRM_SCHEMA_MIGRATION=1 make migrate &&
make rebuild &&
make activate &&
make validate &&
make backup &&
make release-report
```

There is nothing to drain or back up before a first deployment.
Restore accepts `.dump`, `.sql`, and `.sql.xz`, verifies an adjacent `<dump>.sha256`, rejects database-level commands in plain SQL, restores into a temporary database, checks its counts and constraints, swaps the database names, and keeps the previous empty database under a timestamped name.
It refuses a database that already contains publications.

Compare total, primary, public, and search counts with the source, then complete the browser, email, scheduler, and backup checks.

## 8. Cut production over from the single-host stack

Production still runs the stack that `main` deployed before this release process: Compose project `catalog`, started from `deploy/state/docker-compose.yml` in the same checkout, with PostgreSQL in the bind mount `docker/pgdata`, Elasticsearch 6 and 8 plus Solr, and nginx publishing port 80.
The cutover moves the host onto this release process once; every later release follows Section 6.
Replace the legacy containers after verifying the final dump. Keep the PostgreSQL bind mount (`docker/pgdata`) until the archive has restored and its publication counts match the frozen source.

### Rehearse and approve

1. Run this whole section on staging first, with the manifest intended for production and with staging set up like production: the single-host stack at production's commit, restored from a production dump.
   A staging failure stops the cutover; fix the procedure and rehearse again.
2. Record the measured downtime, agree on the window, and announce the downtime. Publish the final release to approve promotion after the rehearsal passes.
   The 2026-10-27 staging rehearsal measured 1150 s from the write freeze to a passing `validate` (restore 121 s, migrate 378 s, rebuild 395 s, activate 88 s, validate 83 s); the hosts' volume, not CPU or memory, sets the pace.

### Prepare while the old site serves

Converge the target CoMSES host through Ansible and confirm its inventory
identity and bind in `/srv/apps/comses-catalog/docker/deploy/host.env`.
Finish convergence before continuing if the file is missing.

Download `release-manifest.json` from **Assets** on the approved GitHub
Release. Compare its SHA-256 with the staging report, copy it to
`$HOME/release-manifest.json` on the target host, and install the release
selector as in Section 3. Set the host identity in the cutover shell.

On the staging rehearsal host:

```sh
HOST_ID=staging
```

On the production host during the approved cutover:

```sh
HOST_ID=prod
```

On the selected host, prepare the release:

```sh
cd /srv/apps/comses-catalog || exit 1
MANIFEST="$HOME/release-manifest.json"
"$HOME/.local/bin/catalog-checkout-archive" "$MANIFEST" || exit 1
make storage-prepare &&
make storage-preflight &&
make configure HOST_ID="${HOST_ID:?set the cutover host identity}" IMPORT_CONFIG="$PWD/deploy/conf/config.ini" &&
make host-check &&
make prepare MANIFEST="$MANIFEST"
```

`storage-preflight` fails until the infrastructure has converged the host with Catalog's backups directory and kernel setting; that convergence belongs before the window.
For a standalone cutover host, add `HTTP_BIND=<address>:<port>` to `make configure` if the proxy uses an address other than loopback.

Before the downtime window, converge the host logging configuration and verify the deploy account can write to `/srv/logs/comses_model_catalog/cutover`.

`IMPORT_CONFIG` copies the old `deploy/conf/config.ini` values for every key of the new template except the database section, so the audit account, Sentry settings and the maintenance Django signing key carry over while the new database gets a new password.
The result lists only the imported key names.

### Freeze writes and take the final dump

From here the site is unavailable.
In bash or zsh, disable automatic restarts for the legacy project before stopping its writers. Keep the database running until the dump is verified:

```sh
DUMP="/srv/backups/comses_model_catalog/cutover-$(date -u +%Y%m%dT%H%M%SZ).dump"
(
  set -e
  set -o pipefail
  set -o noclobber
  umask 027
  OLD_DB="$(docker ps -q --filter label=com.docker.compose.project=catalog --filter label=com.docker.compose.service=db)"
  if [ "$(printf '%s\n' "$OLD_DB" | wc -w)" -ne 1 ]; then
    echo "Expected exactly one running legacy database container" >&2
    exit 1
  fi
  docker ps -aq --filter label=com.docker.compose.project=catalog | xargs -r docker update --restart=no
  docker ps -q --filter label=com.docker.compose.project=catalog | awk -v db="$OLD_DB" '$0 != db' | xargs -r docker stop
  docker exec "$OLD_DB" pg_dump --username catalog --format custom --no-owner --no-privileges comses_catalog > "$DUMP"
  docker exec -i "$OLD_DB" pg_restore --file=/dev/null < "$DUMP"
  (cd "$(dirname "$DUMP")" && sha256sum "$(basename "$DUMP")" > "$(basename "$DUMP").sha256")
  docker exec "$OLD_DB" psql --username catalog --dbname comses_catalog --tuples-only --no-align \
    --command "SELECT count(*), count(*) FILTER (WHERE is_primary) FROM citation_publication;" > "$DUMP.counts"
  docker stop "$OLD_DB"
  docker ps -aq --filter label=com.docker.compose.project=catalog | xargs -r docker rm
)
```

Keep the dump, its checksum and the sibling `.counts` file together. If this block fails, investigate before starting restore.

### Restore, migrate, rebuild, and switch

Run the long phases in their own session so a dropped SSH connection cannot interrupt them. Each run writes logs to a new directory under `/srv/logs/comses_model_catalog/cutover`. After a disconnect, reconnect and follow the corresponding phase log in the printed directory while `pgrep -af 'python3 -m catalogctl'` shows the phase running.

```sh
CUTOVER_LOG_DIR="$(mktemp -d /srv/logs/comses_model_catalog/cutover/run.XXXXXX)" || exit 1
printf 'Cutover logs are in %s\n' "$CUTOVER_LOG_DIR"
run_phase() {
  local log_file="$CUTOVER_LOG_DIR/$1.log" phase_rc
  setsid -w nohup make "$@" >> "$log_file" 2>&1 < /dev/null
  phase_rc=$?
  tail -n 30 "$log_file"
  return "$phase_rc"
}
run_phase restore DUMP="$DUMP" CONFIRM=comses_catalog &&
run_phase migrate CONFIRM_SCHEMA_MIGRATION=1 &&
run_phase rebuild &&
run_phase activate &&
make validate &&
make backup &&
make release-report
```

`make activate` refuses while a container outside the `comses-catalog` project publishes the HTTP port, and names it.

### Verify and accept

1. Confirm `make validate` passes. Run `cat "$DUMP.counts"` for the frozen source's `total|primary` publication counts. Both must match `database_counts.citation_publication` and `database_counts.primary_publication`, respectively, in the release report.
2. Use `https://staging-catalog.comses.net` for rehearsal and `https://catalog.comses.net` for production. Check through that URL and through the edge HAProxy directly, bypassing Cloudflare: browse, search, visualization, a reviewed publication page and `robots.txt` work. Confirm curator export, login, submissions, merges and admin paths return 404.
3. The release report shows the dummy email backend, `make backup-status` reports a verified backup, and the scheduler's `/etc/cron.d/catalog-backup` names the nightly backup.
4. After the checks pass and the service owner accepts the archive, retire the legacy database bind mount (`docker/pgdata`) and any confirmed legacy-only storage. If either count differs or the restore or validation failed, retain the old data and investigate. Keep the verified cutover dump, checksum and source counts with the backups.

## Failures and recovery

| Failed phase | State | Next step |
| --- | --- | --- |
| `prepare`, `backup` | nothing changed; the release keeps serving | fix the cause and rerun |
| `restore` | the temporary and retained database names are recorded before anything is created | `candidate-retry`, then rerun `restore`: a populated copy whose swap never started is dropped, a swap that lost its second rename is finished, and a completed swap that was never recorded is recorded |
| `drain` | some writers may be stopped | `make start`, investigate, rerun from `drain` |
| `migrate`, before schema changes | dependency images may have changed; Django migrations have yet to run | inspect service logs and keep the pre-deploy backup. If the attempt was interrupted and is still in progress, confirm it has stopped and run `CONFIRM_CANDIDATE_RETRY=1 make candidate-retry` before `make start`. Restart the previous release with `make start`. Before redeploying, fix the cause and reset any remaining failed candidate with `candidate-retry` |
| `migrate`, while applying | the database may be partly migrated; the site stays down | investigate; `candidate-retry`, then rerun `migrate` or `prepare` a fixed release; or recover data as below |
| `rebuild` | previous search aliases restored when Elasticsearch answers | investigate, `candidate-retry` (starts the database, Redis, and Elasticsearch, then restores the aliases), rerun `rebuild`, or `prepare` a fixed release and run `migrate` and `rebuild` for it |
| `activate` | the candidate's logs are kept in `docker/deploy/reports/`; if the release applied migrations, its writers are stopped and the site stays down; otherwise the previous runtime and its search aliases are restored and checked; an interruption after the new runtime was verified leaves a journal that `make recover` finishes | read the error and the kept logs; `make recover` if a journal remains; fix and rerun `activate`, `prepare` a fixed release and run `migrate`, `rebuild`, and `activate` for it, or follow the recovery policy |
| `validate` | the new release is active | investigate; `make rollback` if the schema allows (it rebuilds the previous release's search, about seven minutes) |

Always read `make status` before acting.
If activation fails during a cache-only refresh and the database schema still supports the previous release, recovery starts the previous Redis image, clears the candidate's visualization keys, and restarts the previous release. The previous application regenerates its visualization cache as requests arrive.
After an SSH interruption, check `pgrep -af 'python3 -m catalogctl'` and wait for a running controller instead of starting another phase.
A failed or interrupted restore, migration, or rebuild locks its candidate until `CONFIRM_CANDIDATE_RETRY=1 make candidate-retry` records an explicit retry.
After that retry, `make prepare` may replace the candidate with a fixed release.
The first migration attempt on a managed host requires a verified backup of the active release no more than 24 hours old.
Before starting candidate dependencies, the controller retains that backup and records its identity together with the attempt timestamp.
Retries and replacement candidates reverify the retained backup without aging out that selection; backups taken after the attempt began cannot replace it.
Older interrupted candidates without a recorded selection require a verified backup from the 24 hours preceding their original attempt.
If no such backup survives, preserve the installation and follow the recovery policy rather than clearing migration history.

`make status` reports the selection in `candidate.migration_backup`.
Its `directory` identifies `/srv/backups/comses_model_catalog/.migration-backups/<directory>/`, containing `archive.dump`, `archive.dump.sha256` and the original `receipt.json`.
The retained archive is a hard link protected from ordinary retention deletion, not an independent copy or protection against corruption or volume loss.
It remains protected until deployment commits, or until the unchanged previous application resumes and the next migration must select a fresh backup.
Cleanup removes only retained files, never the original backup.
An interruption before recording a selection can leave an unreferenced directory. The cleanup command below keeps recent directories for investigation and protects directories still referenced by saved state.
The replacement keeps the host's restore, drain, and migration records, so a restored host is not restored again and `make start` stays refused once migrations were applied.

### Clean up orphaned migration backups

From `/srv/apps/comses-catalog` on the managed host, preview cleanup:

```sh
make cleanup TARGET=migration-backups
```

The JSON result lists the directories referenced by the candidate or transaction journal under `protected`. It lists directories touched in the last seven days under `recent` and unrecognized paths or contents under `skipped`. Only recognized directories in `.migration-backups` whose modification time is at least seven days old appear in `eligible`.

After reviewing the preview, remove eligible directories with:

```sh
make cleanup TARGET=migration-backups CONFIRM=1
```

The command takes the deployment lock and recalculates eligibility. It only unlinks retained files inside eligible directories. It stops if it cannot verify candidate or journal state. The original backup files, receipts, and latest-backup marker remain in the backups root. The command reports any removal failures and exits nonzero.

### Recovery policy

Section 8 replaces the legacy containers. On that first activation there is no previous controller-managed release to restart.
When upgrading an existing controller-managed installation to the archive, restrict public traffic at the upstream proxy to the archive paths and GET/HEAD before activation. Automatic recovery can restart its preceding write-enabled release if activation fails. Once the archive is active, the controller refuses to prepare or roll back to a pre-archive release.
`make rollback` stops the active release's writers, rebuilds the search generations and the visualization cache with the previous release's own code from the current database, then starts that release; running it again returns to the newer one the same way.
The previous generations are snapshots of an older database, so rebuilding them is what makes search correct after a rollback; the site is unavailable for the rebuild, about seven minutes on the CoMSES hosts.
It is refused while a candidate has applied migrations or has a restore or migration in progress, for the same reason `make start` is.
Before any attempt to resume the active release's writers (`start`, `rollback`, or recovery), the controller invalidates the prepared candidate's drain and rebuild, including when startup only partly succeeds.
Drain and rebuild that candidate again before activation.
Before rebuilding on an active installation, the controller points aliases back to the active release's recorded generations so pruning preserves the targets needed by failure recovery.
Migrations are never reversed, so application rollback is safe only when the previous release works with the new schema; write migrations as expand-then-contract changes so it does.
When it does not, or data itself is damaged, recovery means restoring the verified pre-release backup.
Use a separately approved, isolated installation for that restoration as described below; `make restore` deliberately refuses a host with an active release.

### Data recovery into an isolated installation

Use this when PostgreSQL data is damaged or lost, or a failed migration cannot be repaired by fixing forward.
An interrupted activation uses `make recover`; an ordinary application rollback keeps the current database and uses `make rollback`.
A lost VM with an intact persistent volume may need only infrastructure reconstruction, not database restoration.

Recovery reuses Section 7's first-deployment commands, following `comses/infrastructure` ADR 0043: restore a selected backup with a selected application release, validate it, then approve activation separately.
It does not overwrite or repair the damaged installation's deployment state.
The infrastructure's existing Borg recovery workflow targets comses.net, not Catalog.
Catalog's off-host backup integration and infrastructure recovery orchestration remain deferred; the application commands below can be run directly on a separately provisioned target.

1. Record the incident, exact backup archive and checksum, its receipt and counts, the selected release manifest and SHA-256, and the separate target host/storage.
   Select a backup from before the damage, not automatically the newest one.
   Start with the release that produced it when available; using another release requires checking database/client compatibility and its migrations.
   Record which later writes could be lost and obtain the service owner's data-replacement approval.
2. Preserve the original installation, its database, secrets, release records and incident logs for investigation.
   If it can still accept writes, agree on and enforce a write freeze before replacing service; remove its writer containers so a reboot cannot restart them, and keep its public ingress closed during the incident.
   Restoring an isolated copy for selective record repair does not itself authorize replacing the live database.
3. Have infrastructure provision a separate host with empty application volumes and the Section 7 host contract.
   A different checkout on the original Docker host is insufficient: Catalog uses the fixed `comses-catalog` project and would reuse that host's volumes.
   Do not copy `docker/deploy/state`, runtime Compose files, or database volumes from the damaged installation.
   Provision fresh target configuration and secrets; retain the originals separately.
4. Follow Section 7 through `prepare`, choosing the intended identity at `configure` time; identity cannot later change from staging to production.
   A drill uses `HOST_ID=staging`, `HTTP_BIND=127.0.0.1:80`, no working SMTP credentials and an empty Sentry DSN.
   A production replacement uses its own production configuration, with ingress closed and outbound integrations blocked by the infrastructure until activation approval.
   Do not import production credentials into a drill.

On the isolated target, after Section 7's host checks and `prepare`, set `DUMP` to the selected archive's absolute path:

```sh
(cd "$(dirname "$DUMP")" && sha256sum --check "$(basename "$DUMP").sha256") &&
make restore DUMP="$DUMP" CONFIRM=comses_catalog &&
CONFIRM_SCHEMA_MIGRATION=1 make migrate &&
make rebuild &&
make status
```

Stop here before `activate`.
Only data services and temporary management-command containers have been started; the web service and scheduler remain stopped.
Compare the restore receipt's counts with the backup receipt, inspect representative records, and confirm the migration plan and search validation succeeded.
A successful import or matching counts alone does not establish that the application works.
If a phase fails, use the failure table above on this target; retain the same selected backup and release when retrying.
Changing either input requires a newly reviewed attempt.

For functional checks on a drill, obtain approval to start only its web services on the loopback binding:

```sh
COMPOSE="$(python3 -c 'import json; print(json.load(open("docker/deploy/state/candidate.json"))["compose_file"])')"
docker compose -p comses-catalog -f "$COMPOSE" up -d --no-build --wait django nginx
```

Through an SSH tunnel to the drill's loopback port, run Section 4's archive browser checks. Verify the scheduler is absent and the release uses the dummy email backend.
Stop the temporary web services before retrying any restore, migration, or rebuild:

```sh
docker compose -p comses-catalog -f "$COMPOSE" stop django nginx
docker compose -p comses-catalog -f "$COMPOSE" rm --force django nginx
```

For an actual replacement, the owner must approve the recovered data, accepted loss of later writes, production configuration and integration settings, and the ingress switch.
Then run `make activate`, `make validate`, `make backup`, and `make release-report` on the replacement and have infrastructure switch ingress to it.
`activate` starts the scheduler as well as the application; it is not a read-only validation command.
Keep the original installation unavailable and intact until its retention period and cleanup are approved.
A drill can finish without activation or a traffic switch.

Record backup/release identities, target, phase results, functional checks, elapsed time, and what was not tested outside the disposable host before teardown.
Catalog's current backups share the database's `/srv` volume; loss of that volume is recoverable only if an independent copy exists.
This procedure does not establish off-host backup coverage or a rehearsed production traffic switch.

## Operational reference

### Host layout

Only the scheduler service mounts `CATALOG_BACKUP_DIR` at `/shared/backups`. Controller management commands use disposable scheduler containers.
The controller sets it to `/srv/backups/comses_model_catalog` on managed hosts;
Compose refuses to create a missing source directory. Local development keeps
`docker/shared/backups` through its existing `/shared` mount.

When replacing a release that used the checkout backup bind, keep the canonical
backup directory and its `.backup.lock` intact. Prepare the new candidate, drain
the old Django and scheduler containers, and complete the release with only the scheduler using
the direct mount before removing the obsolete host bind and its fstab entry.
Coordinate that removal with infrastructure convergence so it cannot recreate the
bind. Verify the scheduler's `/shared/backups` source is
`/srv/backups/comses_model_catalog`, then unmount only
`/srv/apps/comses-catalog/docker/deploy/shared/backups`; do not delete or copy the
canonical directory. Retain the old bind while an older release is still needed
for rollback. If backups were stored only in an unmounted checkout directory,
stop writers and migrate that content into the canonical directory before the
switch, preserving ownership and the lock file.

Release state lives on the persistent `/srv` volume inside the Git-ignored `docker/` tree of the operator's checkout:

| Path | Purpose |
| --- | --- |
| `/srv/apps/comses-catalog/docker/deploy/host.env` | fixed `staging` or `prod` identity and HTTP bind |
| `/srv/apps/comses-catalog/docker/secrets/` | Django configuration and PostgreSQL password |
| `/srv/apps/comses-catalog/docker/deploy/state/` | candidate, active, rollback, journal, and history |
| `/srv/apps/comses-catalog/docker/deploy/releases/` | immutable release bundles and rendered Compose files |
| `/srv/apps/comses-catalog/docker/deploy/runtime/` | the active release's Compose file |
| `/srv/apps/comses-catalog/docker/deploy/shared/` | shared directory retained for compatibility with older releases |
| `/srv/apps/comses-catalog/docker/deploy/receipts/`, `reports/` | restore receipts, release reports, and the logs kept from failed activations |
| `/srv/backups/comses_model_catalog/` | the infrastructure's backups root for this workload: verified dumps with their checksums and receipts, the `last-successful-backup` marker, and the `.backup.lock` the backup command and every changing phase hold |

Never delete or `git clean` the `docker/` tree; it holds the secrets and records that match the database volume.
A checkout used for local development may also hold `docker/pgdata` and `docker/shared`; release phases never touch them.
Nothing on the application side lives on the root disk, and no host command runs as root (the processes inside the containers do, as the images define); after the infrastructure replaces the VM instance, its convergence restores the mount, the backups directory, and the kernel setting, and `make storage-preflight` confirms them.
After a reboot every container of the active release restarts on its own; nginx answers 502 until Elasticsearch and Django are up, about four minutes on the CoMSES hosts, and `make validate` confirms the result.
Hosts always use Compose project `comses-catalog`, as the CoMSES infrastructure declares; local development uses `catalog`.
Database and search volumes are named volumes under `/srv/docker` and are never deleted by release phases.

On CoMSES hosts, Ansible sets the nginx bind in `host.env` from inventory.
On standalone hosts, the bind defaults to `127.0.0.1:80`. To change it, rerun
`make configure` with the same `HOST_ID` and an explicit `HTTP_BIND=<address>:<port>`.
The new bind applies when preparing and activating a subsequent release.

### Sentry

Use the same Catalog Sentry project for staging and production. On both
managed hosts, set `SENTRY_DSN` under `[django]` in
`/srv/apps/comses-catalog/docker/secrets/config.ini` before preparing the next release.
Use the project's public HTTPS client DSN from `sentry.comses.net`, in the form
`https://<public-key>@sentry.comses.net/<project-id>`. Catalog uses this value
in Django, scheduled jobs, and the browser. Events carry the release and
the environment label `staging` or `prod`. The browser receives the public DSN
in page HTML.
Python error events can include request headers, IP addresses, and logged-in
user details. The Python SDK scrubs sensitive header values and local variables
whose names match its denylist.
An empty setting disables Sentry. When upgrading a host that used
`RAVEN_PRIVATE_DSN` or `RAVEN_PUBLIC_DSN`, replace both with `SENTRY_DSN`.

The release controller renders the DSN into the candidate's Compose configuration.
Use the default deployment profile for the first release that includes the
Sentry network change. Clearing the DSN takes effect with the next prepared
release.

In the Sentry project, scope every alert rule that pages the on-call team to
the `prod` environment. Check existing project-wide rules for paging actions.
Staging events remain visible in Sentry for QA.
[Sentry alert environment settings](https://docs.sentry.io/api/monitors/update-an-alert-by-id/)

After staging activation, verify a browser event and a server event arrive
with environment `staging` and that neither sends a page. After production
activation, confirm events arrive as `prod`. Coordinate a test with the on-call
team when verifying the production paging rule.

### Logs

Before the first release with file logging, converge the target host's
container-host role. Check that `catalog-logging.service` is active and
`/run/catalog-logging/syslog` is a socket. Use the same receiver configuration
on disposable hosts running staging or production Compose.

On staging and production, Docker forwards Django and Gunicorn output to
`/srv/logs/comses_model_catalog/app/django.log` and nginx output to
`/srv/logs/comses_model_catalog/app/nginx.log` through the local Catalog syslog
receiver. Logrotate runs daily and keeps up to 14 archives per stream. It
checks the 50 MiB threshold when it runs and removes archives over 14 days
old when rotating. It compresses archives after one rotation and signals the
receiver to reopen the current files. An operator with permission to read the
files can follow them with `tail -F`.

Docker's bounded local cache keeps `make logs` and
`docker compose -p comses-catalog -f "$COMPOSE" logs <service>` available for
the current containers. The app log files persist across container replacement.
The other services use the host's default Docker log driver. A failed
activation keeps a diagnostic snapshot in `docker/deploy/reports/`.

### Backups and scheduler

The public web process receives a separate `archive.ini` containing its signing key and database password. The controller creates this file in the host secrets directory at prepare. After migrations, rebuild provisions the `catalog_archive_reader` login with SELECT on the bibliographic tables needed by public pages. Keep the owner's `config.ini` and backups accessible only to management containers. The public browser DSN is rendered into the web environment at prepare. Server-side archive errors go to container logs on the isolated backend network. Private curation routes are available in local development.

During an upgrade the archive detaches private search aliases. Keep their physical generations through the rollback period. After acceptance, an operator can remove the specific obsolete generations after checking that no active, candidate or rollback snapshot references them.

The archive preserves the link status recorded in its snapshot. The scheduler runs only the Catalog nightly backup at 02:00 UTC. For an authorized metadata correction, take a verified backup, drain the web and scheduler, apply the correction privately, then complete the release rebuild, activation and validation before reopening ingress. Archive releases do not enqueue live edits.

`manage.py backup_database` holds `.backup.lock`, writes a PostgreSQL custom-format dump validated with `pg_restore --list`, its SHA-256 file, a JSON receipt, and the `last-successful-backup` marker into the backups root, and removes dumps older than 30 days.
Partial dumps are owner-only from creation; completed backups retain operator ownership and group read access.
The dump and its receipt counts use the same exported PostgreSQL snapshot, so concurrent application edits cannot make those counts describe a later database state.
Receipts created by earlier releases are unchanged and may contain counts taken after the dump.
`make backup` runs the same command before a release and verifies the result from the host; `make backup-status MAX_AGE=86400` fails unless the latest receipt verifies, the marker names it, and it is under a day old.
These backups share the `/srv` volume with the database. Infrastructure must copy completed dumps, checksums and receipts to independent restricted storage. Before production acceptance, restore one such copy on a separate target using the data recovery procedure above and compare its receipt counts and representative records. Record the location and last successful drill with the installation.

```sh
COMPOSE=/srv/apps/comses-catalog/docker/deploy/runtime/docker-compose.yml
docker compose -p comses-catalog -f "$COMPOSE" exec -T scheduler cat /etc/cron.d/catalog-backup </dev/null
docker compose -p comses-catalog -f "$COMPOSE" logs --since 24h scheduler
cat /srv/backups/comses_model_catalog/last-successful-backup
```

### Service image transitions

Routine releases may update digest-pinned PostgreSQL and Redis images within the same major version. The controller checks the numeric tags and confirms the major versions reported by the active and candidate images before taking the site offline. Use the standard `make deploy` command (the default `PROFILE=full`). It takes a fresh PostgreSQL backup and retains it against ordinary pruning before replacing either container. If the release changes only known stateless files and these image pins, applies no schema migrations, and the existing search indexes and aliases pass validation, the deploy reuses search and refreshes the visualization cache during activation. Otherwise it runs the regular rebuild.

Deploy to staging first and run the staging QA above. Check the `migrate` result for the pre-deploy backup and the `validate` output for a healthy `db` and `redis` running their expected pins. Compare database and search counts with the previous release report and check that the visualization page loads after the cache refresh. Publish the GitHub Release only after those checks pass for the exact staging commit.

Same-major Elasticsearch image updates also use `PROFILE=full`. After the PostgreSQL backup is verified and writers are drained, the controller starts the new Elasticsearch image on a separate volume, rebuilds indexes from PostgreSQL, and validates the results before activation. The old Elasticsearch image and volume remain available for recovery and `make rollback`. Later releases with the same Elasticsearch pin keep using the selected volume. `make status` shows the active, candidate, and rollback search volumes. A `null` value for a recorded release indicates the original project volume. Compose may report that it left a volume untouched when it switches volumes. Keep the volumes referenced by those releases and any unfinished transaction.

On staging, verify the new Elasticsearch digest in `make validate`, check search counts and a public search, and confirm `make status` lists a different search volume for the old release. Allow time for the full reindex. Use `make rollback` to return to the previous release on its saved volume. Once the active release uses a managed search volume, `make deploy` rejects builds from before volume selection was introduced.

Major upgrades and image variant changes require a separate service transition. Plan the transition before merging the pin into `main`.

Deploy an isolated nginx image or configuration update with [`PROFILE=code`](#deploy-image-and-dependency-updates-with-profilecode).

### Preview or apply managed-host cleanup

From `/srv/apps/comses-catalog`, run `make cleanup` to preview retired Elasticsearch volumes, orphaned migration backups, and unused local Catalog release images. The output contains a result for each target. Select `TARGET=search-volumes`, `TARGET=migration-backups`, or `TARGET=docker-images` to preview one target. Use `TARGET=all` to explicitly select all three.

Deletion requires `CONFIRM=1` and an explicit target. After reviewing the previews, you can apply all targets together:

```sh
make cleanup TARGET=all CONFIRM=1
```

The controller holds the deployment lock throughout and reports each target's result. Other targets can finish if one fails. A nonzero exit status means at least one target failed, so check each result before retrying. Use `make clean` for local development.

### Clean up retired Elasticsearch volumes

On a managed host with an active release, preview cleanup from `/srv/apps/comses-catalog`:

```sh
make cleanup TARGET=search-volumes
```

Review the JSON output. `protected` lists the search volumes referenced by the active release, rollback, prepared candidate, or an unfinished deployment or rollback transaction. `eligible` lists detached local volumes whose names and Compose labels identify them as Catalog-managed Elasticsearch volumes. A volume attached to a running or stopped container stays in place.

To delete the eligible volumes, run:

```sh
make cleanup TARGET=search-volumes CONFIRM=1
```

The command takes the deployment lock and recomputes eligibility from the current release records and Docker volumes. It reports each removal and returns a nonzero status if any removal fails. Missing or inconsistent release or transaction state stops cleanup before deletion. Inspect `make status` and resolve the state issue before retrying.

### Clean up unused local Catalog images

```sh
make cleanup TARGET=docker-images
make cleanup TARGET=docker-images CONFIRM=1
```

Review the preview before applying. This target only considers images with the Catalog source label and recognized `ghcr.io/comses/catalog` release tags or digests. It checks the image ID and reference of every running or stopped container. It also protects images used by the active release, rollback release, candidate, or transaction journal. Images with unrecognized aliases or multiple tags or digests are skipped. Docker removes images by ID without force or parent pruning. Support images, Docker build caches, and GHCR packages stay in place.

### Image registry, tags, and footer

Hosts accept only image digests, never tags.
The `sha-<commit>` tag is published once per commit; a re-run reuses its digest.
The application footer shows `git describe` from the build, so a later release tag does not change it.
