"""Validation, release reporting, and retired search volume cleanup."""

from __future__ import annotations

import contextlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .activation import ActivationOperations
from .common import CatalogError, atomic_json, log, read_json, require_json, utc_now
from .constants import APPLICATION_SERVICES, FINALIZABLE_CHECKPOINTS, REQUIRED_SERVICES, SCHEMA_VERSION
from .manifest import validate_image, validate_revision

CATALOG_IMAGE_REPOSITORY = "ghcr.io/comses/catalog"
CATALOG_IMAGE_SOURCE = "https://github.com/comses/catalog"
CATALOG_IMAGE_REFERENCE = re.compile(
    rf"{re.escape(CATALOG_IMAGE_REPOSITORY)}"
    r"(?::sha-[0-9a-f]{40}|:v[0-9]{4}\.[0-9]{2}(?:\.[0-9]{1,2})?|@sha256:[0-9a-f]{64})"
)


class ReportingOperations(ActivationOperations):
    """Host inspection and maintenance for operators and the deployment adapter."""

    def running_containers(self, compose_file: Path) -> dict[str, dict[str, Any]]:
        ids = self.compose(compose_file, "ps", "--all", "--quiet").stdout.split()
        if not ids:
            return {}
        inspected = json.loads(self.command_output(["docker", "inspect", *ids]) or "[]")
        containers: dict[str, dict[str, Any]] = {}
        for item in inspected:
            labels = item.get("Config", {}).get("Labels") or {}
            service = labels.get("com.docker.compose.service")
            if service:
                containers[service] = {
                    "image": item.get("Config", {}).get("Image"),
                    "revision": labels.get("org.opencontainers.image.revision"),
                    "state": item.get("State", {}).get("Status"),
                    "health": (item.get("State", {}).get("Health") or {}).get("Status"),
                }
        return containers

    def validate(self) -> dict[str, Any]:
        with self.locked():
            active = require_json(self.layout.active)
            compose_file = self.active_compose()
            checks: dict[str, dict[str, Any]] = {}
            containers = self.running_containers(compose_file)
            for service in REQUIRED_SERVICES:
                container = containers.get(service)
                healthy = bool(
                    container and container["state"] == "running" and container["health"] in (None, "healthy")
                )
                checks[f"service:{service}"] = {"ok": healthy, "detail": container}
            for service in APPLICATION_SERVICES:
                container = containers.get(service) or {}
                checks[f"artifact:{service}"] = {
                    "ok": container.get("image") == active["image"]
                    and container.get("revision") == active["bundle_revision"],
                    "detail": {"running": container.get("image"), "revision": container.get("revision")},
                }
            support = set(active.get("support_images", []))
            for service in set(REQUIRED_SERVICES).difference(APPLICATION_SERVICES):
                image = (containers.get(service) or {}).get("image")
                checks[f"artifact:{service}"] = {"ok": image in support, "detail": {"running": image}}
            for name, action in (
                ("migrations", lambda: self.manage(compose_file, "migrate", "--check")),
                ("search", lambda: self.manage(compose_file, "validate_search_indexes")),
                ("http", lambda: self.verify_runtime(compose_file)),
            ):
                try:
                    action()
                    checks[name] = {"ok": True}
                except CatalogError as error:
                    checks[name] = {"ok": False, "detail": str(error)}
            ok = all(check["ok"] for check in checks.values())
            log(f"Validation {'passed' if ok else 'FAILED'} for {active['release_id']}")
            return {
                "phase": "validate",
                "ok": ok,
                "release_id": active["release_id"],
                "manifest_sha256": active.get("manifest_sha256"),
                "checks": checks,
            }

    def status(self) -> dict[str, Any]:
        host = self.host()
        active = self.active_state()
        rollback = read_json(self.layout.rollback)
        candidate = read_json(self.layout.candidate)
        journal = read_json(self.layout.journal)
        stages = (
            "restore_status",
            "drain_status",
            "migration_status",
            "migration_applied",
            "migration_backup",
            "migration_started_at",
            "data_rebuild_status",
        )
        result: dict[str, Any] = {
            "phase": "status",
            "ok": True,
            "lock_protocol": "inherited-fd-v1",
            "host_id": host.host_id,
            "domain": host.domain,
            "project": host.project_name,
            "http_bind": host.http_bind,
            "active": {
                key: active.get(key)
                for key in ("release_id", "image", "bundle_revision", "manifest_sha256", "deployed_at", "search_volume")
            }
            if active
            else None,
            "rollback": {key: rollback.get(key) for key in ("release_id", "image", "search_volume")}
            if rollback
            else None,
            "candidate": {
                key: candidate.get(key)
                for key in ("release_id", "image", "bundle_revision", "manifest_sha256", "search_volume", *stages)
            }
            if candidate
            else None,
            "journal": {key: journal.get(key) for key in ("operation", "checkpoint")} if journal else None,
        }
        if active:
            with contextlib.suppress(CatalogError, json.JSONDecodeError):
                result["services"] = {
                    service: {"state": info["state"], "health": info["health"]}
                    for service, info in self.running_containers(self.active_compose()).items()
                }
        return result

    def cleanup(self, target: str | None = None, *, confirmed: bool = False) -> dict[str, Any]:
        actions = {
            "search-volumes": self.search_volume_cleanup,
            "migration-backups": self.migration_backup_cleanup,
            "docker-images": self.docker_image_cleanup,
        }
        choices = ", ".join((*actions, "all"))
        if target is None and confirmed:
            raise CatalogError(f"CONFIRM=1 requires an explicit TARGET ({choices})")
        if target not in (None, "all", *actions):
            raise CatalogError(f"cleanup TARGET must be one of: {choices}")
        selected = actions.keys() if target in (None, "all") else (target,)
        results: dict[str, Any] = {}
        with self.locked():
            for name in selected:
                try:
                    results[name] = actions[name](apply=confirmed)
                except (CatalogError, OSError) as error:
                    results[name] = {"ok": False, "error": str(error)}
        return {
            "phase": "cleanup",
            "ok": all(result["ok"] for result in results.values()),
            "dry_run": not confirmed,
            "targets": results,
        }

    def cleanup_release_records(self) -> dict[str, dict[str, Any]]:
        state_files = {
            "active": self.layout.active,
            "rollback": self.layout.rollback,
            "candidate": self.layout.candidate,
            "journal": self.layout.journal,
        }
        releases = {}
        for source, path in state_files.items():
            if path.is_symlink():
                raise CatalogError(f"cannot verify cleanup references through symlinked {source} state")
            releases[source] = read_json(path, required=(source == "active"))
        journal = releases.pop("journal")
        if journal is not None:
            operation = journal.get("operation")
            checkpoint = journal.get("checkpoint")
            if operation not in ("deploy", "rollback") or checkpoint not in (
                "candidate-started",
                "recovered",
                "unrecovered",
                *FINALIZABLE_CHECKPOINTS,
            ):
                raise CatalogError("unrecognized transaction journal; inspect make status and make recover")
            required = "candidate" if operation == "deploy" else "previous_rollback"
            if (
                not journal.get(required)
                or "previous_active" not in journal
                or "previous_rollback" not in journal
                or (
                    checkpoint in FINALIZABLE_CHECKPOINTS
                    and (not journal.get("new_active") or "new_rollback" not in journal)
                )
            ):
                raise CatalogError("transaction journal is missing release state; inspect make status and make recover")
            for field in ("candidate", "previous_active", "previous_rollback", "new_active", "new_rollback"):
                releases[f"journal.{field}"] = journal.get(field)

        records = {}
        for source, release in releases.items():
            if release is None:
                continue
            if not isinstance(release, dict):
                raise CatalogError(f"invalid {source} release state")
            records[source] = release
        return records

    def protected_search_volumes(self, project: str) -> dict[str, list[str]]:
        protected: dict[str, list[str]] = {}
        for source, release in self.cleanup_release_records().items():
            if not all(isinstance(release.get(key), str) and release[key] for key in ("compose_file", "release_dir")):
                raise CatalogError(f"invalid {source} release state; cannot safely identify its search volume")
            compose_file = self.verify_release_artifact(release, source)
            try:
                volume = self.configured_search_volume(self.compose_configuration(compose_file))
            except (CatalogError, KeyError, TypeError, json.JSONDecodeError) as error:
                raise CatalogError(f"cannot verify {source} search volume: {error}") from error
            recorded = release.get("search_volume")
            expected = f"{project}_esdata8" if recorded is None else recorded
            if volume != expected:
                raise CatalogError(f"{source} search volume differs from its recorded release state")
            protected.setdefault(volume, []).append(source)
        return protected

    def search_volume_cleanup(self, apply: bool = False) -> dict[str, Any]:
        with self.locked():
            host = self.host()
            project = host.project_name
            protected = self.protected_search_volumes(project)
            names = self.command_output(
                [
                    "docker",
                    "volume",
                    "ls",
                    "--quiet",
                    "--filter",
                    f"label=com.docker.compose.project={project}",
                    "--filter",
                    "label=com.docker.compose.volume=esdata8",
                    "--filter",
                    "driver=local",
                    "--filter",
                    "dangling=true",
                ]
            ).splitlines()
            catalog_volume = re.compile(rf"{re.escape(project)}_esdata(?:8|-[0-9a-f]{{12}}-[0-9a-f]{{12}})")
            eligible = sorted(name for name in set(names) if catalog_volume.fullmatch(name) and name not in protected)
            removed = []
            failed = {}
            if apply:
                for volume in eligible:
                    try:
                        self.command_output(["docker", "volume", "rm", volume])
                    except CatalogError as error:
                        failed[volume] = str(error)
                    else:
                        removed.append(volume)
            return {
                "phase": "search-volume-cleanup",
                "ok": not failed,
                "dry_run": not apply,
                "host_id": host.host_id,
                "protected": protected,
                "eligible": eligible,
                "removed": removed,
                "failed": failed,
            }

    def docker_image_cleanup(self, apply: bool = False) -> dict[str, Any]:
        with self.locked():
            host = self.host()
            releases = {}
            for source, release in self.cleanup_release_records().items():
                if release.get("host_id") != host.host_id:
                    raise CatalogError(f"{source} release belongs to another host")
                releases[source] = (
                    validate_image(release.get("image")),
                    validate_revision(release.get("bundle_revision")),
                )
            container_ids = self.command_output(["docker", "container", "ls", "--all", "--quiet"]).split()
            in_use = set()
            if container_ids:
                in_use = set(
                    self.command_output(
                        ["docker", "container", "inspect", "--format", "{{.Image}} {{.Config.Image}}", *container_ids]
                    ).split()
                )
            ids = sorted(
                set(
                    self.command_output(
                        [
                            "docker",
                            "image",
                            "ls",
                            "--no-trunc",
                            "--quiet",
                            "--filter",
                            f"label=org.opencontainers.image.source={CATALOG_IMAGE_SOURCE}",
                        ]
                    ).split()
                )
            )
            try:
                images = json.loads(self.command_output(["docker", "image", "inspect", *ids])) if ids else []
            except json.JSONDecodeError as error:
                raise CatalogError("Docker returned invalid image inventory JSON") from error
            protected: dict[str, list[str]] = {}
            skipped: dict[str, str] = {}
            eligible: dict[str, list[str]] = {}
            for image in images:
                image_id = image["Id"]
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
                    raise CatalogError("Docker returned an invalid image ID during cleanup inventory")
                tags = set(image.get("RepoTags") or ()) - {"<none>:<none>"}
                digests = set(image.get("RepoDigests") or ()) - {"<none>@<none>"}
                references = tags | digests
                labels = (image.get("Config") or {}).get("Labels") or {}
                revision = labels.get("org.opencontainers.image.revision")
                reasons = [source for source, (pin, commit) in releases.items() if pin in digests or revision == commit]
                if image_id in in_use or references & in_use:
                    reasons.append("container")
                if reasons:
                    protected[image_id] = reasons
                elif (
                    labels.get("org.opencontainers.image.source") != CATALOG_IMAGE_SOURCE
                    or not references
                    or any(not CATALOG_IMAGE_REFERENCE.fullmatch(ref) for ref in references)
                ):
                    skipped[image_id] = "image has missing or unrecognized Catalog release references"
                elif len(tags) > 1 or len(digests) > 1:
                    skipped[image_id] = "image has multiple tags or digests"
                else:
                    eligible[image_id] = sorted(references)

            removed = []
            failed = {}
            if apply:
                for image_id in sorted(eligible):
                    try:
                        self.command_output(["docker", "image", "rm", "--no-prune", image_id])
                    except CatalogError as error:
                        failed[image_id] = str(error)
                    else:
                        removed.append(image_id)
            return {
                "phase": "docker-image-cleanup",
                "ok": not failed,
                "dry_run": not apply,
                "host_id": host.host_id,
                "protected": protected,
                "skipped": skipped,
                "eligible": eligible,
                "removed": removed,
                "failed": failed,
            }

    def release_report(self) -> dict[str, Any]:
        with self.locked():
            host = self.host()
            active = require_json(self.layout.active)
            compose_file = self.active_compose()
            user, database = self.db_identity(compose_file)
            settings_output = self.command_output(
                self.compose_command(
                    compose_file,
                    "run",
                    "--rm",
                    "--no-deps",
                    "django",
                    "python3",
                    "-c",
                    "import django; django.setup(); "
                    "from django.conf import settings; import psycopg2; "
                    "print(settings.EMAIL_BACKEND); print(psycopg2.__version__)",
                )
            ).splitlines()
            search_validation = (
                self.manage(compose_file, "validate_search_indexes", capture=True).stdout or ""
            ).strip()
            images = self.command_output(self.compose_command(compose_file, "config", "--images")).splitlines()
            report = {
                "schema_version": SCHEMA_VERSION,
                "phase": "release-report",
                "ok": True,
                "generated_at": utc_now(),
                "host_id": host.host_id,
                "domain": host.domain,
                "active": active,
                "rollback": read_json(self.layout.rollback),
                "candidate": read_json(self.layout.candidate),
                "service_images": images,
                "postgres": self.postgres_versions(compose_file, user, database),
                "database_counts": self.database_counts(compose_file, user, database),
                "email_backend": settings_output[0] if settings_output else "unknown",
                "psycopg2": settings_output[1] if len(settings_output) > 1 else "unknown",
                "search_aliases": self.alias_targets(compose_file),
                "search_validation": search_validation,
                "latest_backup": self.backup_status(),
                "warnings": ["Backups are on-host only; host or attached-volume loss is unrecoverable."],
            }
            path = (
                self.layout.reports / f"release-{active['release_id']}-{datetime.now(timezone.utc):%Y%m%dT%H%M%SZ}.json"
            )
            atomic_json(path, report)
            report["path"] = str(path)
            log(f"Release report written: {path}")
            return report
