# catalog

[![Catalog Docker CI](https://github.com/comses/catalog/actions/workflows/docker-build.yml/badge.svg)](https://github.com/comses/catalog/actions/workflows/docker-build.yml)

The deployed Catalog is a read-only archive of reviewed publications that reference computational artifacts. It exposes browsing, search and visualizations. The local development installation also includes the private curation tools.
It is developed by [CoMSES Net](https://www.comses.net), and uses the [Citation](https://github.com/comses/citation) package as a Git submodule.

## Community support needed

This project needs maintainers to help with dependency upgrades, deployment upkeep, and the companion Citation package.
Please contact CoMSES Net if you are interested in contributing.

## Local development

Install current Docker Engine and Docker Compose v2, then run:

```sh
git clone --recurse-submodules https://github.com/comses/catalog.git
cd catalog
make bootstrap
make up
```

Open <http://localhost:8000>.

To replace the disposable local database from a dump:

```sh
make dev-restore DUMP=./catalog.sql.xz CONFIRM=comses_catalog
```

Custom `.dump` archives are checked with `pg_restore --list` before stopping Django or replacing the development database.
This rejects invalid or unsupported archive headers; it does not guarantee that all archive contents can be restored.

Run the release checks with:

```sh
make lint format-check
make check
make migrations-check
make cite-check
make cite-migrations-check
make test-all
make deploy-controller-test
```

Use `make format` to format Catalog's Python code with Ruff and `make lint` to check lint rules and import order.
Use `make lint-fix` to apply Ruff's safe lint fixes, then run `make format`.
Ruff excludes historical migrations and the Citation submodule; use `make cite-format` for Citation.
After changing Python dependencies in `pyproject.toml`, run `make lock` to update `uv.lock`.
Run `git config blame.ignoreRevsFile .git-blame-ignore-revs` to omit recorded formatting commits from local Git blame.

## Deployment

Staging and production are independent installations on separate Docker hosts, each with its own database and backups.
CI publishes the image and its companion manifest to GHCR. On managed staging, `make deploy TARGET=staging RELEASE=<full-commit>` selects that build for QA.
Staging also accepts a published version tag.
Add `PROFILE=code` for compatible image and dependency updates to reuse the existing backup, search indexes, and visualization cache.
Publish a final GitHub Release for the staging-approved commit. Publication approves production promotion. CI promotes the image digest and verifies that the published manifest matches the GHCR copy byte-for-byte.
On managed production, `make deploy TARGET=prod RELEASE=<version-tag>` deploys the digest pinned in that manifest.

Follow [the release and deployment runbook](docs/deployment-runbook.md) for regular releases, first deployments, rollback, and recovery.
Use [the deployment acceptance guide](docs/deployment-acceptance-testing.md) only to validate the release machinery on personal forks and disposable hosts.
