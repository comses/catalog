"""Deploy a Catalog build or release on an existing managed host."""

from __future__ import annotations

import contextlib
import fcntl
import hashlib
import io
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from pathlib import Path
from urllib.request import urlopen

from catalogctl.common import CatalogError, atomic_write, log, read_json, require_json
from catalogctl.constants import CANONICAL_CHECKOUT, REVISION_RE
from catalogctl.controller import Controller
from catalogctl.layout import Layout
from catalogctl.manifest import load_manifest

REPOSITORY = "comses/catalog"
IMAGE_REPOSITORY = f"ghcr.io/{REPOSITORY}"
FINAL_TAG_RE = re.compile(r"v[0-9]{4}\.[0-9]{2}(\.[0-9]{1,2})?")
ARCHIVE_FLOOR_REF = "refs/catalog/archive-floor"
ORIGIN_MAIN_REF = "refs/remotes/origin/main"
ORAS_VERSION = "1.4.0"
# SHA-256 digests for the official Linux release archives.
ORAS_LINUX_ASSETS = {
    "x86_64": ("amd64", "d8e1dce2fd8ce996f1d901845b688eb0cf505a6082897606f053825bb47935d1"),
    "aarch64": ("arm64", "0791fc200831563e498638d30e8ee8aac20ad1da2610760120fe3f770e12a8a4"),
}


def oras_executable() -> str:
    existing = shutil.which("oras")
    if existing:
        return existing
    destination = Path.home() / ".local/bin/oras"
    if destination.is_file() and os.access(destination, os.X_OK):
        return str(destination)

    asset = ORAS_LINUX_ASSETS.get(platform.machine())
    if sys.platform != "linux" or asset is None:
        raise CatalogError("install ORAS on PATH for this platform before running make deploy")
    architecture, digest = asset
    url = (
        f"https://github.com/oras-project/oras/releases/download/v{ORAS_VERSION}/"
        f"oras_{ORAS_VERSION}_linux_{architecture}.tar.gz"
    )
    log(f"Downloading ORAS {ORAS_VERSION} for {architecture}")
    with urlopen(url, timeout=60) as response:
        archive = response.read()
    if hashlib.sha256(archive).hexdigest() != digest:
        raise CatalogError(f"ORAS {ORAS_VERSION} download failed SHA-256 verification")
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as release:
        member = release.getmember("oras")
        if not member.isfile():
            raise CatalogError("ORAS release archive does not contain a regular oras executable")
        with release.extractfile(member) as executable:
            atomic_write(destination, executable.read(), mode=0o755)
    log(f"Installed ORAS at {destination}")
    return str(destination)


def fetch_final_release(tag: str, path: Path) -> str:
    url = f"https://api.github.com/repos/{REPOSITORY}/releases/tags/{tag}"
    with urlopen(url, timeout=30) as response:
        release = json.load(response)
    if (
        not isinstance(release, dict)
        or release.get("tag_name") != tag
        or release.get("draft") is not False
        or release.get("prerelease") is not False
    ):
        raise CatalogError(f"{tag} must be a published final Catalog GitHub Release")
    asset_url = f"https://github.com/{REPOSITORY}/releases/download/{tag}/{path.name}"
    if not any(asset.get("browser_download_url") == asset_url for asset in release.get("assets", [])):
        raise CatalogError(f"{tag} has no published {path.name} asset")
    with urlopen(asset_url, timeout=30) as response:
        path.write_bytes(response.read())

    # GitHub's target_commitish can be a branch name. Resolve the tag itself.
    ref = f"refs/tags/{tag}"
    peeled_ref = f"{ref}^{{}}"
    result = subprocess.check_output(
        ["git", "ls-remote", "--exit-code", "origin", ref, peeled_ref], cwd=CANONICAL_CHECKOUT, text=True
    )
    revisions = {}
    for line in result.splitlines():
        revision, _, returned_ref = line.partition("\t")
        revisions[returned_ref] = revision
    revision = revisions.get(peeled_ref, revisions.get(ref, ""))
    if not REVISION_RE.fullmatch(revision):
        raise CatalogError(f"could not resolve the Catalog release tag {tag}")
    return revision


def resolve_release(tag: str, directory: Path) -> tuple[Path, str, str]:
    oras = oras_executable()
    path = directory / "release-manifest.json"
    if tag.startswith("sha-"):
        revision = tag.removeprefix("sha-")
        subprocess.run(
            [oras, "pull", "--output", str(directory), f"{IMAGE_REPOSITORY}:manifest-{tag}"],
            check=True,
        )
    else:
        revision = fetch_final_release(tag, path)

    manifest, manifest_sha = load_manifest(path)
    if manifest["catalog_revision"] != revision or manifest["image"].split("@", 1)[0] != IMAGE_REPOSITORY:
        raise CatalogError("the release manifest does not identify the requested canonical Catalog build")
    tagged_image = subprocess.check_output(
        [oras, "resolve", "--full-reference", f"{IMAGE_REPOSITORY}:{tag}"], text=True
    ).strip()
    if tagged_image != manifest["image"]:
        raise CatalogError(f"the GHCR image tag {tag} does not match the release manifest's image digest")
    return path, revision, manifest_sha


@contextlib.contextmanager
def deployment_lock(path: Path):
    try:
        lock = path.open("a+")
    except PermissionError:
        lock = path.open("r")
    with lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield lock.fileno()


def archive_selector(revision: str) -> Path:
    selector = Path.home() / ".local/bin/catalog-checkout-archive"
    try:
        floor = subprocess.check_output(
            ["git", "rev-parse", "--verify", "--quiet", ARCHIVE_FLOOR_REF],
            cwd=CANONICAL_CHECKOUT,
            text=True,
        ).strip()
    except subprocess.CalledProcessError as error:
        if error.returncode != 1:
            raise
        floor = None

    if floor is None or not (selector.is_file() and os.access(selector, os.X_OK)):
        install_floor = revision if floor is None else floor
        subprocess.run(
            ["git", "fetch", "origin", f"+refs/heads/main:{ORIGIN_MAIN_REF}"],
            cwd=CANONICAL_CHECKOUT,
            check=True,
        )
        script = subprocess.check_output(
            ["git", "show", f"{ORIGIN_MAIN_REF}:scripts/checkout-archive-release.sh"],
            cwd=CANONICAL_CHECKOUT,
        )
        with tempfile.TemporaryDirectory(prefix="catalog-selector-") as directory:
            installer = Path(directory) / selector.name
            installer.write_bytes(script)
            subprocess.run(["bash", installer, "--install", install_floor], cwd=CANONICAL_CHECKOUT, check=True)
        log(f"Installed archive release selector with floor {install_floor}")
    return selector


def require_search_volume_support(revision: str) -> None:
    source = ["git", "show", f"{revision}:base.yml"]
    try:
        config = subprocess.check_output(source, cwd=CANONICAL_CHECKOUT, stderr=subprocess.DEVNULL, text=True)
    except subprocess.CalledProcessError:
        subprocess.run(
            ["git", "fetch", "origin", f"+refs/heads/main:{ORIGIN_MAIN_REF}"],
            cwd=CANONICAL_CHECKOUT,
            check=True,
        )
        config = subprocess.check_output(source, cwd=CANONICAL_CHECKOUT, text=True)
    if "${CATALOG_SEARCH_VOLUME:-" not in config:
        raise CatalogError("release predates managed search volumes; use make rollback for the previous release")


def phase(name: str, *arguments: str, lock_fd: int | None = None) -> None:
    environment = os.environ.copy()
    environment.pop("CATALOG_LOCK_FD", None)
    descriptors = ()
    if lock_fd is not None:
        environment["CATALOG_LOCK_FD"] = str(lock_fd)
        descriptors = (lock_fd,)
    log(f"Running {name}")
    subprocess.run(
        ["make", "--no-print-directory", name, *arguments],
        cwd=CANONICAL_CHECKOUT,
        env=environment,
        pass_fds=descriptors,
        check=True,
    )


def finish_deploy(lock_fd: int) -> None:
    phase("drain", lock_fd=lock_fd)
    phase("migrate", "CONFIRM_SCHEMA_MIGRATION=1", lock_fd=lock_fd)
    for name in ("rebuild", "activate", "validate", "release-report"):
        phase(name, lock_fd=lock_fd)


def deploy(target: str, tag: str, destination: Path, *, emergency: bool = False, profile: str = "full") -> None:
    if profile not in {"full", "code"}:
        raise CatalogError("set PROFILE=full or PROFILE=code")
    if target not in {"staging", "prod"}:
        raise CatalogError("set TARGET=staging or TARGET=prod")
    build_revision = tag.removeprefix("sha-")
    is_build = REVISION_RE.fullmatch(build_revision) is not None
    is_final_tag = FINAL_TAG_RE.fullmatch(tag) is not None
    if emergency and (target != "prod" or not is_build):
        raise CatalogError("EMERGENCY=1 requires TARGET=prod RELEASE=<full 40-character lowercase Git commit>")
    if target == "staging" and not (is_build or is_final_tag):
        raise CatalogError(
            "staging requires RELEASE=vYYYY.MM or RELEASE=vYYYY.MM.N, or a full 40-character lowercase Git commit"
        )
    if target == "prod" and not emergency and not is_final_tag:
        raise CatalogError(
            "production requires an approved RELEASE=vYYYY.MM or RELEASE=vYYYY.MM.N, or EMERGENCY=1 with a build SHA"
        )
    if is_build:
        tag = f"sha-{build_revision}"

    layout = Layout.from_environment()
    if not layout.active.is_file():
        raise CatalogError(
            "make deploy requires an active managed release; see the first-deployment or cutover runbook"
        )
    controller = Controller(CANONICAL_CHECKOUT, layout)
    if controller.host().host_id != target:
        raise CatalogError(f"TARGET={target} does not match the configured host identity")
    if emergency:
        log(f"Emergency production deployment of {tag}")
    manifest_path, revision, manifest_sha = resolve_release(tag, destination)

    with deployment_lock(layout.lock) as lock_fd:
        active = require_json(layout.active)
        if layout.journal.exists():
            raise CatalogError("an unfinished transaction journal exists; inspect make status and make recover")
        if active.get("search_volume"):
            require_search_volume_support(revision)
        selector = archive_selector(revision)
        subprocess.run([selector, manifest_path], cwd=CANONICAL_CHECKOUT, check=True)
        phase("prepare", f"MANIFEST={manifest_path}", lock_fd=lock_fd)
        if active.get("manifest_sha256") == manifest_sha:
            phase("validate", lock_fd=lock_fd)
            phase("release-report", lock_fd=lock_fd)
            return
        candidate = require_json(layout.candidate)
        if candidate.get("manifest_sha256") != manifest_sha:
            raise CatalogError("the prepared candidate does not match the requested manifest; inspect make status")
        for stage in ("restore_status", "migration_status", "data_rebuild_status"):
            if candidate.get(stage) in {"failed", "in_progress"}:
                raise CatalogError(f"candidate {stage} requires recovery; inspect make status and the runbook")
        if profile == "code":
            for name in ("code-ready", "activate", "validate", "release-report"):
                phase(name, lock_fd=lock_fd)
            return
        if candidate.get("migration_started_at"):
            # Migration retries use the pre-migration backup retained by the controller.
            finish_deploy(lock_fd)
            return

    # The backup command in the scheduler container must acquire this lock itself.
    phase("backup")
    with deployment_lock(layout.lock) as lock_fd:
        if layout.journal.exists() or read_json(layout.active) != active or read_json(layout.candidate) != candidate:
            raise CatalogError("deployment state changed during backup; inspect make status before continuing")
        head = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=CANONICAL_CHECKOUT, text=True).strip()
        if head != revision:
            raise CatalogError("the Catalog checkout changed during backup; inspect make status before continuing")
        finish_deploy(lock_fd)


def main() -> int:
    try:
        with tempfile.TemporaryDirectory(prefix="catalog-deploy-") as directory:
            deploy(
                os.environ.get("TARGET", ""),
                os.environ.get("RELEASE", ""),
                Path(directory),
                emergency=os.environ.get("EMERGENCY") == "1",
                profile=os.environ.get("PROFILE") or "full",
            )
    except (CatalogError, OSError, ValueError, subprocess.CalledProcessError) as error:
        log(f"ERROR: {error}")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
