"""The candidate release: preparation, writer drain, migration, and retry after a failure."""

from __future__ import annotations

import configparser
import getpass
import io
import json
import os
import re
import shutil
import tarfile
import uuid
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .common import (
    CatalogError,
    append_json_line,
    atomic_json,
    fsync_directory,
    log,
    read_json,
    sha256_file,
    sha256_tree,
    utc_now,
)
from .constants import (
    APPLICATION_SERVICES,
    CONTROLLER_VERSION,
    DEPENDENCY_SERVICES,
    HOST_CANDIDATE_FIELDS,
    SCHEMA_VERSION,
    WRITER_SERVICES,
)
from .manifest import load_manifest, release_id
from .search import SearchOperations

ELASTICSEARCH_IMAGE = "docker.elastic.co/elasticsearch/elasticsearch"
ROUTINE_SUPPORT_UPDATES = {
    "db": ("postgres", "postgres", r"^postgres \(PostgreSQL\) (\d+)\."),
    "redis": ("redis", "redis-server", r"^Redis server v=(\d+)\."),
    "elasticsearch": (
        ELASTICSEARCH_IMAGE,
        "/usr/share/elasticsearch/bin/elasticsearch",
        r"(?m)^Version: (\d+)\.",
    ),
}


class CandidateOperations(SearchOperations):
    """A candidate is prepared while the current release serves and locked once it changes the host."""

    @staticmethod
    def require_archive_compatible_release(active_compose: Path, target_compose: Path) -> None:
        archive_urls = "catalog/archive_urls.py"
        if (active_compose.parent / archive_urls).is_file() and not (target_compose.parent / archive_urls).is_file():
            raise CatalogError("release would reopen the pre-archive site; use an archive-compatible release")

    def compose_configuration(self, compose_file: Path) -> dict[str, Any]:
        result = self.compose(compose_file, "config", "--format", "json")
        return json.loads(result.stdout)

    @staticmethod
    def support_service_images(config: dict[str, Any]) -> dict[str, str]:
        services = config["services"]
        return {name: spec["image"] for name, spec in services.items() if name not in APPLICATION_SERVICES}

    @staticmethod
    def configured_search_volume(config: dict[str, Any]) -> str:
        mounts = config["services"]["elasticsearch"].get("volumes", [])
        for mount in mounts:
            if mount["target"] == "/usr/share/elasticsearch/data" and mount["type"] == "volume":
                return config["volumes"][mount["source"]]["name"]
        raise CatalogError("Elasticsearch needs a named volume at /usr/share/elasticsearch/data")

    def check_support_image_transition(
        self, compose_file: Path, previous: dict[str, str], proposed: dict[str, str]
    ) -> list[str]:
        if previous.keys() != proposed.keys():
            raise CatalogError("support service list changed; follow the runbook's service image transitions")
        changed = sorted(name for name, image in proposed.items() if image != previous[name])
        unsupported = [name for name in changed if name != "nginx" and name not in ROUTINE_SUPPORT_UPDATES]
        if unsupported:
            raise CatalogError(
                f"unsupported service image change for {', '.join(unsupported)}; "
                "follow the runbook's service image transitions"
            )
        stateful = [name for name in changed if name in ROUTINE_SUPPORT_UPDATES]
        majors: dict[str, str] = {}
        for name in stateful:
            repository, _, _ = ROUTINE_SUPPORT_UPDATES[name]
            tag = rf"{re.escape(repository)}:(\d+)(?:\.\d+){{0,2}}@sha256:[0-9a-f]{{64}}"
            old_tag = re.fullmatch(tag, previous[name])
            new_tag = re.fullmatch(tag, proposed[name])
            if not old_tag or not new_tag or old_tag[1] != new_tag[1]:
                raise CatalogError(
                    f"{name} requires a separate service transition; routine updates use the same major "
                    f"and a numeric {repository} tag"
                )
            majors[name] = new_tag[1]
        if changed:
            self.compose(compose_file, "pull", *changed, capture=False)
        for name in stateful:
            _, binary, version_pattern = ROUTINE_SUPPORT_UPDATES[name]
            for image in (previous[name], proposed[name]):
                version = self.command_output(
                    [
                        "docker",
                        "run",
                        "--rm",
                        "--pull=never",
                        "--network",
                        "none",
                        "--entrypoint",
                        binary,
                        image,
                        "--version",
                    ]
                )
                match = re.search(version_pattern, version)
                if not match or match[1] != majors[name]:
                    raise CatalogError(
                        f"{image} reports unexpected {name} version {version!r}; use a separate service transition"
                    )
            log(f"Prepared same-major {name} image update; deploy with PROFILE=full")
        return stateful

    def require_empty_runtime(self) -> None:
        label = f"label=com.docker.compose.project={self.host().project_name}"
        containers = self.command_output(["docker", "ps", "-a", "--filter", label, "--format", "{{.Names}}"])
        volumes = self.command_output(["docker", "volume", "ls", "--filter", label, "--format", "{{.Name}}"])
        existing = sorted(containers.split() + volumes.split())
        if existing:
            raise CatalogError(
                "a first deployment needs an empty Docker runtime, but these Compose containers or "
                f"volumes already exist: {', '.join(existing)}; retire that stack explicitly first"
            )

    def foreign_http_publishers(self) -> list[str]:
        host = self.host()
        port = host.http_bind.rpartition(":")[2]
        listing = self.command_output(
            [
                "docker",
                "ps",
                "--filter",
                f"publish={port}",
                "--format",
                '{{.Names}}\t{{.Label "com.docker.compose.project"}}',
            ]
        )
        publishers = []
        for line in listing.splitlines():
            name, _, project = line.partition("\t")
            if project != host.project_name:
                publishers.append(f"{name} ({project or 'no Compose project'})")
        return sorted(publishers)

    def require_clean_revision(self, revision: str) -> str:
        head = self.command_output(["git", "rev-parse", "HEAD"], cwd=self.root)
        if head != revision:
            raise CatalogError(
                f"checkout HEAD {head} is not the manifest's Catalog commit; use the host archive release selector"
            )
        status = self.command_output(["git", "status", "--porcelain", "--untracked-files=normal"], cwd=self.root)
        if status:
            raise CatalogError("candidate creation requires a clean checkout")
        citation_status = self.command_output(
            ["git", "-C", "citation", "status", "--porcelain", "--untracked-files=normal"],
            cwd=self.root,
        )
        if citation_status:
            raise CatalogError("citation submodule must be clean")

        expected_citation = self.command_output(["git", "rev-parse", f"{revision}:citation"], cwd=self.root)
        citation_checkout = self.command_output(["git", "-C", "citation", "rev-parse", "HEAD"], cwd=self.root)
        if citation_checkout != expected_citation:
            raise CatalogError("citation checkout does not match the Catalog gitlink")
        return expected_citation

    def pull_and_verify_image(self, image: str, revision: str, citation_revision: str) -> dict[str, str]:
        self.runner.run(["docker", "pull", image], capture=False)
        labels_raw = self.command_output(["docker", "image", "inspect", image, "--format", "{{json .Config.Labels}}"])
        labels = json.loads(labels_raw or "{}")
        built_from = labels.get("org.opencontainers.image.revision")
        if built_from != revision:
            raise CatalogError(
                f"image {image} was built from {built_from}, not the manifest's Catalog commit {revision}"
            )
        image_citation_revision = labels.get("org.comses.catalog.citation-revision")
        if image_citation_revision != citation_revision:
            raise CatalogError("image Citation revision label does not match the Catalog gitlink")
        return labels

    def archive_release(self, revision: str, release_dir: Path) -> str:
        archive = self.runner.run(
            ["git", "archive", "--format=tar", revision],
            cwd=self.root,
            text=False,
        ).stdout
        temporary = release_dir.with_name(f".{release_dir.name}.{uuid.uuid4().hex}")
        temporary.mkdir(parents=True)
        try:
            with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as bundle:
                bundle.extractall(temporary, filter="data")
            expected = sha256_tree(temporary)
            if release_dir.exists():
                actual = sha256_tree(release_dir, excluded={"docker-compose.yml"})
                if actual != expected:
                    raise CatalogError(f"existing release bundle was modified: {release_dir}")
                return expected
            os.replace(temporary, release_dir)
            fsync_directory(release_dir.parent)
            return expected
        finally:
            shutil.rmtree(temporary, ignore_errors=True)

    def prepare(self, manifest_path: Path) -> dict[str, Any]:
        manifest, manifest_sha256 = load_manifest(manifest_path)
        image = manifest["image"]
        revision = manifest["catalog_revision"]
        candidate_id = release_id(revision, image)
        assert candidate_id is not None
        with self.locked():
            self.host_check()
            if self.layout.journal.exists():
                raise CatalogError("an unfinished transaction journal exists; run make recover")
            active = self.active_state()
            rollback = read_json(self.layout.rollback)
            existing = read_json(self.layout.candidate)
            if active and active.get("release_id") == candidate_id:
                if existing and existing["release_id"] != candidate_id:
                    raise CatalogError(
                        f"release {candidate_id} is active but candidate {existing['release_id']} is pending"
                    )
                log(f"Release {candidate_id} is already active")
                return {"phase": "prepare", "ok": True, "already_active": True, "release_id": candidate_id}
            if rollback and rollback.get("release_id") == candidate_id:
                raise CatalogError(f"release {candidate_id} is the rollback release; use make rollback instead")
            if existing and existing.get("manifest_sha256") == manifest_sha256:
                self.candidate_state()
                log(f"Candidate {candidate_id} is already prepared")
                return {
                    "phase": "prepare",
                    "ok": True,
                    "already": True,
                    "release_id": candidate_id,
                    "manifest_sha256": manifest_sha256,
                    "stateful_image_updates": existing.get("stateful_image_updates", []),
                    "search_volume": existing.get("search_volume"),
                }
            # A finished stage is a host fact the replacement inherits; only an unsettled one locks the candidate.
            if existing and any(
                existing.get(stage) in {"in_progress", "failed"}
                for stage in ("restore_status", "migration_status", "data_rebuild_status")
            ):
                raise CatalogError("the existing candidate is locked by restore, migration, or rebuild state")
            inherited = {key: existing[key] for key in HOST_CANDIDATE_FIELDS if key in existing} if existing else {}
            if not active and not existing:
                self.require_empty_runtime()
            config = configparser.ConfigParser()
            config.read(self.layout.secrets / "config.ini")
            sentry_dsn = config.get("django", "SENTRY_DSN", fallback="")
            if sentry_dsn:
                sentry_url = urlsplit(sentry_dsn)
                if (
                    sentry_url.scheme != "https"
                    or not sentry_url.hostname
                    or not sentry_url.username
                    or sentry_url.password is not None
                ):
                    raise CatalogError("SENTRY_DSN must be a public HTTPS Sentry DSN")
            citation_revision = self.require_clean_revision(revision)
            if citation_revision != manifest["citation_revision"]:
                raise CatalogError("the Catalog gitlink does not match the manifest's Citation revision")
            self.pull_and_verify_image(image, revision, citation_revision)
            release_dir = self.layout.releases / candidate_id
            release_dir.parent.mkdir(parents=True, exist_ok=True)
            bundle_sha256 = self.archive_release(revision, release_dir)
            self.ensure_archive_config()
            compose_file = release_dir / "docker-compose.yml"
            host = self.host()
            active_compose = self.verify_release_artifact(active, "active") if active else None
            search_volume = active.get("search_volume") if active else None
            default_search_volume = f"{host.project_name}_esdata8"
            previous_support = {}
            previous_search_volume = None
            if active_compose:
                self.require_archive_compatible_release(active_compose, compose_file)
                active_configuration = self.compose_configuration(active_compose)
                previous_support = self.support_service_images(active_configuration)
                if "elasticsearch" in previous_support:
                    previous_search_volume = self.configured_search_volume(active_configuration)
                    if previous_search_volume != (active.get("search_volume") or default_search_volume):
                        raise CatalogError("the active Elasticsearch volume does not match the recorded release")
                    new_search = next(
                        (pin for pin in manifest["support_images"] if pin.startswith(f"{ELASTICSEARCH_IMAGE}:")),
                        None,
                    )
                    if new_search and new_search != previous_support["elasticsearch"]:
                        search_volume = f"{host.project_name}_esdata-{candidate_id}"
            environment = os.environ.copy()
            environment.update(
                COMPOSE_PROJECT_NAME=host.project_name,
                CATALOG_IMAGE=image,
                CATALOG_BUNDLE_REVISION=revision,
                CATALOG_CONFIG_DIR=str(self.layout.secrets),
                CATALOG_SENTRY_DSN=sentry_dsn,
                CATALOG_SENTRY_NETWORK_INTERNAL="false" if sentry_dsn else "true",
                CATALOG_SHARED_DIR=str(self.layout.shared),
                CATALOG_BACKUP_DIR=str(self.layout.backups),
                CATALOG_BUNDLE_DIR=str(release_dir),
                CATALOG_HTTP_BIND=host.http_bind,
                CATALOG_DOMAIN=host.domain,
                CATALOG_ENV=host.environment,
                CATALOG_SEARCH_VOLUME=search_volume or "",
            )
            self.runner.run(
                ["bash", "scripts/compose.sh", host.environment, str(compose_file)],
                cwd=release_dir,
                env=environment,
                capture=False,
            )
            candidate_configuration = self.compose_configuration(compose_file)
            support_services = self.support_service_images(candidate_configuration)
            support_images = sorted(set(support_services.values()))
            if support_images != sorted(manifest["support_images"]):
                raise CatalogError("the rendered support images differ from the release manifest")
            if "elasticsearch" in support_services:
                candidate_search_volume = self.configured_search_volume(candidate_configuration)
                if candidate_search_volume != (search_volume or default_search_volume):
                    raise CatalogError("the rendered Elasticsearch volume does not match the selected search volume")
                if previous_search_volume is not None:
                    image_changed = previous_support["elasticsearch"] != support_services["elasticsearch"]
                    volume_changed = previous_search_volume != candidate_search_volume
                    if image_changed != volume_changed:
                        raise CatalogError("the Elasticsearch pin and search volume must change together")
            stateful_updates = (
                self.check_support_image_transition(compose_file, previous_support, support_services)
                if active_compose
                else []
            )
            if sha256_tree(release_dir, excluded={"docker-compose.yml"}) != bundle_sha256:
                raise CatalogError("release bundle changed while the candidate was rendered")
            candidate = {
                "schema_version": SCHEMA_VERSION,
                "controller_version": CONTROLLER_VERSION,
                "operation_id": uuid.uuid4().hex,
                "host_id": host.host_id,
                "image": image,
                "bundle_revision": revision,
                "citation_revision": citation_revision,
                "manifest": manifest,
                "manifest_sha256": manifest_sha256,
                "release_id": candidate_id,
                "release_dir": str(release_dir),
                "compose_file": str(compose_file),
                "compose_sha256": sha256_file(compose_file),
                "bundle_sha256": bundle_sha256,
                "support_images": support_images,
                "stateful_image_updates": stateful_updates,
                "search_volume": search_volume,
                "created_at": utc_now(),
                "restore_status": "not_required" if active else "pending",
                "drain_status": "pending" if active else "not_required",
                "migration_status": "unmigrated",
                "data_rebuild_status": "pending",
                **inherited,
            }
            atomic_json(self.layout.candidate, candidate)
            log(f"Candidate {candidate_id} prepared from {image}")
            return {
                "phase": "prepare",
                "ok": True,
                "release_id": candidate_id,
                "manifest_sha256": manifest_sha256,
                "image": image,
                "support_images": support_images,
                "stateful_image_updates": stateful_updates,
                "search_volume": search_volume,
                "restore_required": candidate["restore_status"] == "pending",
            }

    def stop_writers(self, compose_file: Path) -> None:
        """Stops the writers and removes their containers, so a daemon restart or reboot cannot revive them."""
        for service in WRITER_SERVICES:
            self.compose(compose_file, "stop", "--timeout", "120", service, capture=False)
        self.compose(compose_file, "rm", "--force", *WRITER_SERVICES, capture=False)

    @staticmethod
    def require_writers_drained(candidate: dict[str, Any], active: dict[str, Any] | None) -> None:
        """A host with an active release changes its database or search only while that release's writers are stopped."""
        if active and candidate.get("drain_status") != "drained":
            raise CatalogError("stop the active release's writers first: make drain")

    def writers_resumed(self) -> None:
        """The active release's writers run again, so the candidate's drain and its rebuilt generations are stale."""
        candidate = read_json(self.layout.candidate)
        if not candidate:
            return
        values: dict[str, Any] = {}
        if candidate.get("drain_status") == "drained":
            values["drain_status"] = "pending"
        if candidate.get("code_preflight"):
            values["code_preflight"] = None
        if candidate.get("data_rebuild_status") == "succeeded":
            values.update(data_rebuild_status="pending", search_aliases_after=None)
        if not candidate.get("migration_applied") and candidate.get("migration_status") != "in_progress":
            values.update(migration_backup=None, migration_started_at=None)
        if values:
            self.update_candidate(candidate, **values)
            if "migration_backup" in values:
                self.release_migration_backup(candidate)

    def require_schema_untouched_by_candidate(self) -> None:
        """Refuses to run a previous release while a candidate changed, or is changing, the database."""
        candidate = read_json(self.layout.candidate)
        if not candidate:
            return
        for stage in ("restore_status", "migration_status"):
            if candidate.get(stage) == "in_progress":
                raise CatalogError(
                    f"candidate {candidate['release_id']} has {stage} in progress; wait for it or investigate"
                )
        if candidate.get("migration_applied"):
            raise CatalogError(
                f"migrations were applied for candidate {candidate['release_id']}; the previous release "
                "may not match the schema, so finish the release or follow the recovery policy"
            )

    def migrations_pending(self, compose_file: Path) -> bool:
        # migrate --check exits non-zero while unapplied migrations exist.
        try:
            self.manage(compose_file, "migrate", "--check", capture=True)
        except CatalogError:
            return True
        return False

    def code_profile_changes(
        self, active: dict[str, Any], candidate: dict[str, Any], *, allow_stateful_pins: bool = False
    ) -> list[str]:
        def changed_paths(cwd: Path, previous: str, proposed: str) -> list[str]:
            result = self.runner.run(["git", "diff", "--no-renames", "--name-only", "-z", previous, proposed], cwd=cwd)
            return result.stdout.split("\0")[:-1]

        def without_image_pins(revision: str, path: str, repositories: str) -> str:
            source = self.runner.run(["git", "show", f"{revision}:{path}"], cwd=self.root).stdout
            return re.sub(rf"(?m)^(    image: (?:{repositories})):[^\n]+$", r"\1", source)

        previous, proposed = active["bundle_revision"], candidate["bundle_revision"]
        safe_catalog_files = {
            "pyproject.toml",
            "uv.lock",
            "deploy/images/django.Dockerfile",
            "deploy/nginx/catalog-haproxy.conf",
            "README.md",
        }
        safe_citation_files = {"pyproject.toml", "uv.lock", "Dockerfile", "README.md", "CHANGELOG.md"}
        unsafe = []
        for path in changed_paths(self.root, previous, proposed):
            if path == "citation":
                citation_paths = changed_paths(
                    self.root / "citation", active["citation_revision"], candidate["citation_revision"]
                )
                unsafe.extend(
                    f"citation/{path}"
                    for path in citation_paths
                    if path not in safe_citation_files
                    and not path.startswith(("docs/", ".github/", "citation/static/", "citation/templates/"))
                )
            elif path == "staging.yml" or (allow_stateful_pins and path == "base.yml"):
                repositories = "nginx" if path == "staging.yml" else "postgres|redis"
                if without_image_pins(previous, path, repositories) != without_image_pins(proposed, path, repositories):
                    unsafe.append(path)
            elif path not in safe_catalog_files and not path.startswith(
                ("docs/", ".github/", "catalog/static/", "catalog/core/templates/")
            ):
                unsafe.append(path)
        return unsafe

    def code_ready(self) -> dict[str, Any]:
        with self.locked():
            if self.layout.journal.exists():
                raise CatalogError("an unfinished transaction journal exists; run make recover")
            active = self.active_state()
            candidate = self.candidate_state()
            if not active or candidate.get("migration_started_at") or candidate.get("migration_applied"):
                raise CatalogError(
                    "PROFILE=code requires an active release and a candidate without prior migration work"
                )
            if any(
                candidate.get(stage) in {"failed", "in_progress"}
                for stage in ("restore_status", "migration_status", "data_rebuild_status")
            ):
                raise CatalogError("candidate requires recovery; inspect make status and the runbook")
            self.verify_release_artifact(active, "active")
            compose_file = Path(candidate["compose_file"])
            if candidate.get("stateful_image_updates"):
                raise CatalogError("stateful image updates require PROFILE=full and a deployment backup")
            unsafe = self.code_profile_changes(active, candidate)
            if unsafe:
                raise CatalogError(
                    f"PROFILE=code cannot reuse data after changes to {', '.join(unsafe)}; use PROFILE=full"
                )
            backup = self.backup_status(86400)
            if not backup["ok"] or backup["age_seconds"] < 0:
                raise CatalogError(
                    "PROFILE=code requires a verified backup from the last 24 hours; run make backup first"
                )
            self.manage(compose_file, "makemigrations", "--check", "--dry-run")
            if self.migrations_pending(compose_file):
                raise CatalogError(
                    "candidate migration check failed; inspect the migrations and use PROFILE=full if needed"
                )
            self.manage(compose_file, "validate_search_indexes")
            aliases = self.alias_targets(compose_file)
            if not aliases or aliases != active.get("search_aliases"):
                raise CatalogError("active search aliases differ from the recorded release; inspect make status")
            cache_check = self.manage(compose_file, "populate_visualization_cache", "--check", capture=True)
            cache_status = (cache_check.stdout or "").strip()
            if cache_status not in {"compatible", "incompatible"}:
                raise CatalogError("candidate did not report visualization cache compatibility")
            self.drain()
            ready = {
                "backup": backup["archive"],
                "search_aliases": aliases,
                "visualization_cache": "refresh" if cache_status == "incompatible" else "reused",
            }
            self.update_candidate(self.candidate_state(), code_preflight=ready)
            return {"phase": "code-ready", "ok": True, **ready}

    def drain(self) -> dict[str, Any]:
        with self.locked():
            candidate = self.candidate_state()
            active = self.active_state()
            if not active:
                return {"phase": "drain", "ok": True, "already": True, "stopped": [], "reason": "no active release"}
            compose_file = self.verify_release_artifact(active, "active")
            # Re-run even when recorded as drained: nothing else proves the writers are still down.
            self.stop_writers(compose_file)
            if candidate.get("drain_status") == "drained":
                return {"phase": "drain", "ok": True, "already": True, "stopped": list(WRITER_SERVICES)}
            self.update_candidate(candidate, drain_status="drained", drained_at=utc_now())
            log(f"Writers of {active['release_id']} stopped; the site is unavailable until activate")
            return {
                "phase": "drain",
                "ok": True,
                "stopped": list(WRITER_SERVICES),
                "release_id": active["release_id"],
            }

    def migrate(self, confirmed: bool) -> dict[str, Any]:
        if not confirmed:
            raise CatalogError("set CONFIRM_SCHEMA_MIGRATION=1 to run migrate")
        with self.locked():
            candidate = self.candidate_state()
            if candidate["migration_status"] == "succeeded":
                return {"phase": "migrate", "ok": True, "already": True, "plan": candidate.get("migration_plan", [])}
            if candidate["migration_status"] != "unmigrated":
                raise CatalogError(
                    f"candidate migration status is {candidate['migration_status']}; "
                    "investigate, then run CONFIRM_CANDIDATE_RETRY=1 make candidate-retry"
                )
            active = self.active_state()
            backup = None
            if active:
                self.verify_release_artifact(active, "active")
                self.require_writers_drained(candidate, active)
            elif candidate.get("restore_status") != "succeeded":
                raise CatalogError("fresh-host migration requires a successful restore receipt")
            compose_file = Path(candidate["compose_file"])
            if active:
                backup = self.select_migration_backup(candidate, active)
            candidate = self.update_candidate(
                candidate,
                code_preflight=None,
                migration_status="in_progress",
                migration_started_at=candidate.get("migration_started_at") or utc_now(),
                migration_applied=bool(candidate.get("migration_applied")),
                migration_backup=backup,
            )
            try:
                self.compose(compose_file, "up", "-d", "--wait", *DEPENDENCY_SERVICES, capture=False)
                self.manage(compose_file, "makemigrations", "--check", "--dry-run")
                plan = (self.manage(compose_file, "migrate", "--plan", capture=True).stdout or "").splitlines()
                for line in plan:
                    log(f"plan: {line}")
                if self.migrations_pending(compose_file):
                    candidate = self.update_candidate(candidate, migration_plan=plan, migration_applied=True)
                    self.manage(compose_file, "migrate", "--noinput")
                    self.manage(compose_file, "migrate", "--check")
                else:
                    candidate = self.update_candidate(candidate, migration_plan=plan)
            except Exception as error:
                applied = bool(candidate.get("migration_applied"))
                self.update_candidate(
                    candidate,
                    migration_status="failed",
                    migration_failed_at=utc_now(),
                    migration_error=str(error),
                )
                if applied:
                    raise CatalogError(
                        f"migration failed after changes were applied; the database may be partly migrated: {error}"
                    ) from error
                raise CatalogError(
                    f"dependency startup or migration checks failed before schema migrations were applied; "
                    f"try make start to restart the previous release: {error}"
                ) from error
            self.update_candidate(candidate, migration_status="succeeded", migration_completed_at=utc_now())
            log("Migrations applied; the application stays stopped until activate")
            return {
                "phase": "migrate",
                "ok": True,
                "plan": plan,
                "backup": backup["receipt"]["archive"] if backup else None,
            }

    def candidate_retry(self, confirmed: bool) -> dict[str, Any]:
        if not confirmed:
            raise CatalogError("set CONFIRM_CANDIDATE_RETRY=1 after investigating the failed operation")
        with self.locked():
            if self.layout.journal.exists():
                raise CatalogError("an unfinished transaction journal exists; run make recover")
            candidate = self.candidate_state()
            migration_status = candidate["migration_status"]
            rebuild_status = candidate["data_rebuild_status"]
            restore_status = candidate.get("restore_status")
            if restore_status in {"failed", "in_progress"}:
                next_values = {"restore_status": "pending"}
                stage = "restore"
            elif migration_status in {"failed", "in_progress"}:
                next_values = {
                    "migration_status": "unmigrated",
                    "data_rebuild_status": "pending",
                }
                stage = "migrate"
            elif rebuild_status in {"failed", "in_progress"}:
                aliases_before = candidate.get("search_aliases_before")
                if not isinstance(aliases_before, dict):
                    raise CatalogError("candidate has no pre-rebuild search alias snapshot")
                compose_file = Path(candidate["compose_file"])
                self.compose(compose_file, "up", "-d", "--wait", *DEPENDENCY_SERVICES, capture=False)
                self.set_alias_targets(compose_file, aliases_before)
                if self.alias_targets(compose_file) != aliases_before:
                    raise CatalogError("could not restore the pre-rebuild search aliases")
                next_values = {"data_rebuild_status": "pending"}
                stage = "rebuild"
            else:
                raise CatalogError("candidate has no failed or interrupted stage to retry")
            for key in list(candidate):
                if (
                    key.startswith("migration_failed_")
                    or key.startswith("data_rebuild_failed_")
                    or key.startswith("restore_failed_")
                    or key in {"migration_error", "data_rebuild_error", "restore_error"}
                ):
                    candidate.pop(key)
            candidate = self.update_candidate(
                candidate,
                **next_values,
                incident_reset_at=utc_now(),
                incident_reset_by=getpass.getuser(),
            )
            append_json_line(
                self.layout.history,
                {
                    "schema_version": SCHEMA_VERSION,
                    "operation": "candidate-retry",
                    "result": "authorized",
                    "host_id": self.host().host_id,
                    "release_id": candidate["release_id"],
                    "stage": stage,
                    "timestamp": utc_now(),
                },
            )
            log(f"Candidate unlocked for {stage}; rerun that phase")
            return {"phase": "candidate-retry", "ok": True, "stage": stage, "release_id": candidate["release_id"]}
