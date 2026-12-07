import contextlib
import fcntl
import hashlib
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from catalogctl.common import CatalogError, sha256_file
from catalogctl.layout import Layout

import deploy

REVISION = "d4db2b21bda97d660adf5a319c9afe01e9f6e238"
TAG = f"sha-{REVISION}"
FINAL_TAG = "v2026.12.1"
FINAL_ASSET = f"https://github.com/comses/catalog/releases/download/{FINAL_TAG}/release-manifest.json"
FINAL_METADATA = f"https://api.github.com/repos/comses/catalog/releases/tags/{FINAL_TAG}"


class DeployTest(unittest.TestCase):
    def setUp(self):
        stack = contextlib.ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(tempfile.TemporaryDirectory()))
        self.layout = Layout(root / "docker", root / "backups")
        self.layout.state.mkdir(parents=True)
        self.layout.backups.mkdir()
        self.write_host("staging", "staging-catalog.comses.net")
        self.layout.active.write_text(json.dumps({"schema_version": 1, "manifest_sha256": "old"}))
        self.manifest_path = root / "release-manifest.json"
        self.manifest = {
            "kind": "catalog-release",
            "schema_version": 2,
            "catalog_revision": REVISION,
            "citation_revision": "a" * 40,
            "image": "ghcr.io/comses/catalog@sha256:" + "b" * 64,
            "support_images": ["postgres@sha256:" + "c" * 64],
            "search_backend": None,
            "base_image": None,
            "dependencies": {},
            "build": {},
        }
        self.tagged_image = self.manifest["image"]
        self.tag = TAG
        self.remote_revision = REVISION
        self.annotated_tag = True
        self.release = {
            "tag_name": FINAL_TAG,
            "draft": False,
            "prerelease": False,
            "assets": [{"browser_download_url": FINAL_ASSET}],
        }
        self.selector = root / ".local/bin/catalog-checkout-archive"
        self.selector.parent.mkdir(parents=True)
        self.selector.touch(mode=0o700)
        self.floor = REVISION
        self.installed_floor = None
        self.phases = []
        self.active = False
        self.fail_phase = None
        self.replace_during_backup = False
        self.target_compose = "services: {}\n"
        self.lookup = stack.enter_context(
            mock.patch.object(deploy.subprocess, "check_output", side_effect=self.check_output)
        )
        self.run = stack.enter_context(mock.patch.object(deploy.subprocess, "run", side_effect=self.command))
        self.http = stack.enter_context(mock.patch.object(deploy, "urlopen", side_effect=self.urlopen))
        self.which = stack.enter_context(mock.patch.object(deploy.shutil, "which", return_value="oras"))
        stack.enter_context(mock.patch.object(Path, "home", return_value=root))
        stack.enter_context(mock.patch.object(deploy, "CANONICAL_CHECKOUT", root))
        stack.enter_context(
            mock.patch.dict(
                os.environ, CATALOG_HOST_DIR=str(self.layout.root), CATALOG_BACKUP_DIR=str(self.layout.backups)
            )
        )

    def write_host(self, host_id, domain):
        self.layout.host_env.write_text(
            f"CATALOG_HOST_ID={host_id}\nCATALOG_ENV={host_id}\nCATALOG_DOMAIN={domain}\n"
            "COMPOSE_PROJECT_NAME=comses-catalog\nCATALOG_HTTP_BIND=127.0.0.1:80\n"
        )
        self.layout.host_env.chmod(0o644)

    def check_output(self, args, **kwargs):
        if args[0] == "oras":
            self.assertEqual(args, ["oras", "resolve", "--full-reference", f"ghcr.io/comses/catalog:{self.tag}"])
            return self.tagged_image + "\n"
        if args[:2] == ["git", "ls-remote"]:
            ref = f"refs/tags/{FINAL_TAG}"
            peeled_ref = f"{ref}^{{}}"
            self.assertEqual(args, ["git", "ls-remote", "--exit-code", "origin", ref, peeled_ref])
            if self.annotated_tag:
                return f"{'f' * 40}\t{ref}\n{self.remote_revision}\t{peeled_ref}\n"
            return f"{self.remote_revision}\t{ref}\n"
        if args[:2] == ["git", "show"]:
            if args[2] == f"{REVISION}:base.yml":
                return self.target_compose
            self.assertEqual(args[2], "refs/remotes/origin/main:scripts/checkout-archive-release.sh")
            return b"#!/usr/bin/env bash\n"
        if args[:3] == ["git", "rev-parse", "--verify"]:
            self.assertEqual(args[3:], ["--quiet", "refs/catalog/archive-floor"])
            if self.floor is None:
                raise subprocess.CalledProcessError(1, args)
            return self.floor + "\n"
        self.assertEqual(args, ["git", "rev-parse", "HEAD"])
        return REVISION

    def urlopen(self, url, *, timeout):
        self.assertEqual(timeout, 30)
        if url == FINAL_METADATA:
            return io.BytesIO(json.dumps(self.release).encode())
        self.assertEqual(url, FINAL_ASSET)
        return io.BytesIO(json.dumps(self.manifest).encode())

    def command(self, args, **kwargs):
        if args[:2] == ["git", "fetch"]:
            self.assertEqual(args[2:], ["origin", "+refs/heads/main:refs/remotes/origin/main"])
            return
        if args[0] == "bash":
            self.assertEqual(args[1].read_bytes(), b"#!/usr/bin/env bash\n")
            self.assertEqual(args[2], "--install")
            self.installed_floor = args[3]
            self.selector.touch(mode=0o700)
            return
        if args[0] == "oras":
            self.assertEqual(
                args,
                ["oras", "pull", "--output", str(self.manifest_path.parent), f"ghcr.io/comses/catalog:manifest-{TAG}"],
            )
            self.manifest_path.write_text(json.dumps(self.manifest))
            return
        if args[0] == self.selector:
            self.assertEqual(args, [self.selector, self.manifest_path])
            return
        name = args[2]
        self.phases.append(name)
        lock_fd = kwargs["env"].get("CATALOG_LOCK_FD")
        with self.layout.lock.open("r") as other:
            if name == "backup":
                self.assertIsNone(lock_fd)
                fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:
                self.assertEqual(kwargs["pass_fds"], (int(lock_fd),))
                self.assertEqual(os.fstat(int(lock_fd)).st_ino, self.layout.lock.stat().st_ino)
                with self.assertRaises(BlockingIOError):
                    fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        if name == self.fail_phase:
            raise subprocess.CalledProcessError(1, args)
        if name == "prepare" and not self.active and not self.layout.candidate.exists():
            self.assertEqual(args[3], f"MANIFEST={self.manifest_path}")
            self.layout.candidate.write_text(
                json.dumps({"schema_version": 1, "manifest_sha256": sha256_file(self.manifest_path)})
            )
        if name == "migrate":
            self.assertEqual(args[3], "CONFIRM_SCHEMA_MIGRATION=1")
        if name == "backup" and self.replace_during_backup:
            self.layout.candidate.write_text(json.dumps({"schema_version": 1, "manifest_sha256": "other"}))

    def deploy(self, target="staging", tag=TAG, *, emergency=False, profile="full"):
        self.tag = TAG if tag == REVISION else tag
        deploy.deploy(target, tag, self.manifest_path.parent, emergency=emergency, profile=profile)

    def test_deploys_the_matching_manifest_in_phase_order(self):
        self.deploy("staging", REVISION)
        self.assertEqual(
            self.phases, ["prepare", "backup", "drain", "migrate", "rebuild", "activate", "validate", "release-report"]
        )
        self.http.assert_not_called()
        self.assertIsNone(self.installed_floor)

    def test_staging_accepts_a_final_release_tag_and_uses_its_published_manifest(self):
        self.deploy("staging", FINAL_TAG)
        self.assertEqual(
            self.http.call_args_list, [mock.call(FINAL_METADATA, timeout=30), mock.call(FINAL_ASSET, timeout=30)]
        )
        self.assertFalse(any(call.args[0][0] == "oras" for call in self.run.call_args_list))
        self.assertIn("activate", self.phases)

    def test_release_without_search_volume_support_is_rejected_before_checkout(self):
        active = json.loads(self.layout.active.read_text())
        active["search_volume"] = "comses-catalog_esdata-candidate"
        self.layout.active.write_text(json.dumps(active))
        with self.assertRaisesRegex(deploy.CatalogError, "predates managed search volumes"):
            self.deploy()
        self.assertEqual(self.phases, [])
        self.assertNotIn(self.selector, [call.args[0][0] for call in self.run.call_args_list])

    def test_code_profile_runs_preflight_and_activation_instead_of_backup_and_rebuild(self):
        self.deploy(profile="code")
        self.assertEqual(self.phases, ["prepare", "code-ready", "activate", "validate", "release-report"])

    def test_code_profile_stops_when_preflight_fails(self):
        self.fail_phase = "code-ready"
        with self.assertRaises(subprocess.CalledProcessError):
            self.deploy(profile="code")
        self.assertEqual(self.phases, ["prepare", "code-ready"])

    def test_bootstraps_oras_and_reuses_it_without_path(self):
        self.which.return_value = None
        binary = b"fixture executable"
        payload = io.BytesIO()
        with tarfile.open(fileobj=payload, mode="w:gz") as archive:
            member = tarfile.TarInfo("oras")
            member.size = len(binary)
            archive.addfile(member, io.BytesIO(binary))
        digest = hashlib.sha256(payload.getvalue()).hexdigest()
        self.http.side_effect = None
        self.http.return_value = io.BytesIO(payload.getvalue())
        destination = self.selector.with_name("oras")
        with (
            mock.patch.object(deploy.platform, "machine", return_value="x86_64"),
            mock.patch.dict(deploy.ORAS_LINUX_ASSETS, x86_64=("amd64", digest)),
        ):
            self.assertEqual(deploy.oras_executable(), str(destination))
            self.assertEqual(deploy.oras_executable(), str(destination))
        self.http.assert_called_once()
        self.assertEqual(destination.read_bytes(), binary)
        self.assertTrue(os.access(destination, os.X_OK))

    def test_rejects_an_oras_download_with_the_wrong_checksum(self):
        self.which.return_value = None
        self.http.side_effect = None
        self.http.return_value = io.BytesIO(b"corrupt download")
        with (
            mock.patch.object(deploy.platform, "machine", return_value="x86_64"),
            self.assertRaisesRegex(CatalogError, "failed SHA-256 verification"),
        ):
            deploy.oras_executable()
        self.assertFalse(self.selector.with_name("oras").exists())

    def test_bootstraps_missing_floor_and_reinstalls_a_missing_selector(self):
        for floor, selector_exists in ((None, False), (None, True), ("a" * 40, False)):
            with self.subTest(floor=floor, selector_exists=selector_exists):
                self.floor = floor
                self.installed_floor = None
                if not selector_exists:
                    self.selector.unlink()
                self.deploy()
                self.assertEqual(self.installed_floor, floor or REVISION)

    def test_production_uses_the_final_release_asset_and_the_same_phases(self):
        self.write_host("prod", "catalog.comses.net")
        self.deploy("prod", FINAL_TAG)
        self.assertEqual(
            self.phases, ["prepare", "backup", "drain", "migrate", "rebuild", "activate", "validate", "release-report"]
        )
        self.assertEqual(
            self.http.call_args_list, [mock.call(FINAL_METADATA, timeout=30), mock.call(FINAL_ASSET, timeout=30)]
        )
        self.assertFalse(any(call.args[0][0] == "oras" for call in self.run.call_args_list))

    def test_already_active_build_only_validates_and_reports_after_prepare(self):
        self.active = True
        self.manifest_path.write_text(json.dumps(self.manifest))
        self.layout.active.write_text(
            json.dumps({"schema_version": 1, "manifest_sha256": sha256_file(self.manifest_path)})
        )
        self.deploy()
        self.assertEqual(self.phases, ["prepare", "validate", "release-report"])

    def test_resuming_after_migration_skips_a_backup_with_the_previous_release(self):
        self.manifest_path.write_text(json.dumps(self.manifest))
        self.layout.candidate.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "manifest_sha256": sha256_file(self.manifest_path),
                    "migration_started_at": "2026-12-05T22:50:00Z",
                    "migration_status": "succeeded",
                }
            )
        )
        self.deploy()
        self.assertEqual(
            self.phases, ["prepare", "drain", "migrate", "rebuild", "activate", "validate", "release-report"]
        )

    def test_refuses_target_mismatch_before_contacting_github_or_ghcr(self):
        self.write_host("prod", "catalog.comses.net")
        with self.assertRaisesRegex(CatalogError, "does not match the configured host identity"):
            self.deploy()
        self.write_host("staging", "staging-catalog.comses.net")
        with self.assertRaisesRegex(CatalogError, "does not match the configured host identity"):
            self.deploy("prod", FINAL_TAG)
        self.lookup.assert_not_called()
        self.run.assert_not_called()
        self.http.assert_not_called()

    def test_refuses_build_tags_for_normal_production_deploys(self):
        for build in (TAG, REVISION):
            with self.subTest(build=build):
                with self.assertRaisesRegex(CatalogError, "production requires an approved RELEASE"):
                    self.deploy("prod", build)
        self.lookup.assert_not_called()
        self.run.assert_not_called()
        self.http.assert_not_called()

    def test_staging_rejects_invalid_release_selectors(self):
        for release in ("sha-123", "v2026.12.1-rc.1"):
            with self.subTest(release=release):
                with self.assertRaisesRegex(CatalogError, "staging requires RELEASE"):
                    self.deploy("staging", release)
        self.lookup.assert_not_called()
        self.run.assert_not_called()
        self.http.assert_not_called()

    def test_refuses_unmanaged_production_before_resolving_release(self):
        self.write_host("prod", "catalog.comses.net")
        self.layout.active.unlink()
        with self.assertRaisesRegex(CatalogError, "see the first-deployment or cutover runbook"):
            self.deploy("prod", FINAL_TAG)
        self.http.assert_not_called()
        self.run.assert_not_called()

    def test_production_refuses_prereleases_and_releases_missing_the_manifest_asset(self):
        self.write_host("prod", "catalog.comses.net")
        self.release["prerelease"] = True
        with self.assertRaisesRegex(CatalogError, "must be a published final Catalog GitHub Release"):
            self.deploy("prod", FINAL_TAG)
        self.release.update(prerelease=False, assets=[])
        with self.assertRaisesRegex(CatalogError, "has no published release-manifest.json asset"):
            self.deploy("prod", FINAL_TAG)
        self.assertEqual(self.http.call_args_list, [mock.call(FINAL_METADATA, timeout=30)] * 2)
        self.lookup.assert_not_called()
        self.run.assert_not_called()

    def test_production_accepts_a_lightweight_release_tag(self):
        self.write_host("prod", "catalog.comses.net")
        self.annotated_tag = False
        self.deploy("prod", FINAL_TAG)
        self.assertIn("activate", self.phases)

    def test_emergency_production_deploy_resolves_the_sha_in_ghcr(self):
        self.write_host("prod", "catalog.comses.net")
        self.deploy("prod", REVISION, emergency=True)
        self.http.assert_not_called()
        self.assertIn("backup", self.phases)
        self.assertIn("activate", self.phases)

    def test_emergency_requires_production_and_a_full_build_sha(self):
        for target, release in (("staging", TAG), ("prod", FINAL_TAG), ("prod", "sha-123")):
            with self.subTest(target=target, release=release):
                with self.assertRaisesRegex(CatalogError, "EMERGENCY=1 requires TARGET=prod"):
                    self.deploy(target, release, emergency=True)
        self.run.assert_not_called()

    def test_production_checks_manifest_revision_against_the_annotated_tag(self):
        self.write_host("prod", "catalog.comses.net")
        self.remote_revision = "e" * 40
        with self.assertRaisesRegex(CatalogError, "does not identify the requested"):
            self.deploy("prod", FINAL_TAG)
        self.run.assert_not_called()

    def test_refuses_a_manifest_for_another_revision(self):
        self.manifest["catalog_revision"] = "a" * 40
        with self.assertRaisesRegex(CatalogError, "does not identify the requested"):
            self.deploy()
        self.assertEqual(self.run.call_count, 1)

    def test_refuses_a_manifest_that_disagrees_with_the_tagged_image(self):
        self.tagged_image = "ghcr.io/comses/catalog@sha256:" + "a" * 64
        with self.assertRaisesRegex(CatalogError, "does not match the release manifest's image digest"):
            self.deploy()
        self.assertEqual(self.run.call_count, 1)

    def test_does_not_drain_if_backup_fails_or_candidate_changes(self):
        self.fail_phase = "backup"
        with self.assertRaises(subprocess.CalledProcessError):
            self.deploy()
        self.assertEqual(self.phases, ["prepare", "backup"])

        self.fail_phase = None
        self.replace_during_backup = True
        self.phases.clear()
        with self.assertRaisesRegex(CatalogError, "state changed during backup"):
            self.deploy()
        self.assertEqual(self.phases, ["prepare", "backup"])
